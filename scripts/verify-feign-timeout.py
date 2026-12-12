#!/usr/bin/env python3
"""下游变慢时，调用方会不会被拖死；超时之后，服务端还会不会继续提交。

造慢的办法不用 tc/netem（jre 镜像里没有，也懒得给它加 NET_ADMIN），直接借 MySQL
的行锁：开一个会话 `select ... for update` 锁住 1001 的库存行，然后下单——
inventory 的条件更新会卡在这把锁上，对 order 来说就是"下游变慢"。

这个场景真正想看的是两件事：

1. **order 侧**：Feign 配置了 read-timeout 5000，下单应该在 5 秒左右失败，
   而不是等 MySQL 的 innodb_lock_wait_timeout（默认 50 秒）。超时配置是"防雪崩"
   的第一道闸，配了不生效等于没配。

2. **inventory 侧**：这是我们最担心的。order 5 秒超时放弃之后，inventory 的
   事务并没有被取消，它还在等那把锁。等锁一释放，它会把扣减做完——
   于是就有了一条 DEDUCT 流水，但订单表里根本没有这个订单号。
   **超时不等于失败**，这就是分布式事务里最经典的脏数据来源。

检查项：
    A 基线：正常下单 200，并且是秒级返回
    B 锁住库存行后下单：4~9 秒返回 5xx（超时生效），不是等到 40 秒
    C 这次失败没有产生订单
    D 锁释放后：inventory 是否还是把扣减做完了（孤儿流水）
    E 恢复后下单正常，连接池没被打死

用法：
    python3 scripts/verify-feign-timeout.py
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8088")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()
PRODUCT_ID = int(os.environ.get("PRODUCT_ID", "1001"))
START_STOCK = 60
LOCK_SECONDS = int(os.environ.get("LOCK_SECONDS", "15"))
READ_TIMEOUT_MS = 5000

results = []
run_tag = str(int(time.time()))


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def sql(schema, statement):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", schema, "-e", statement],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def http(method, url, token=None, body=None, headers=None, timeout=90):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            return exc.code, {}
    except Exception:  # noqa: BLE001
        return 0, {}


def login():
    st, body = http("POST", GATEWAY + "/api/auth/login", body={"username": "admin", "password": "admin123"}, timeout=20)
    if st != 200:
        print("登录失败 status={}".format(st))
        sys.exit(1)
    return body["data"]["accessToken"]


def place(token, tag, timeout=90):
    started = time.time()
    st, body = http(
        "POST",
        GATEWAY + "/api/orders",
        token=token,
        body={"items": [{"productId": PRODUCT_ID, "quantity": 1}]},
        headers={"X-Idempotency-Key": "feign-timeout-{}-{}".format(run_tag, tag)},
        timeout=timeout,
    )
    return st, body, time.time() - started


def reset():
    sql("yichen_inventory", "update t_inventory set available = {} where product_id = {};".format(START_STOCK, PRODUCT_ID))
    subprocess.run(
        [*COMPOSE, "exec", "-T", "redis", "redis-cli", "DEL", "yichen:inventory:{}".format(PRODUCT_ID)],
        capture_output=True,
        timeout=60,
    )


def available():
    return int(sql("yichen_inventory", "select available from t_inventory where product_id = {};".format(PRODUCT_ID)))


def deduct_flows():
    return int(sql(
        "yichen_inventory",
        "select count(*) from t_inventory_log where product_id = {} and type = 'DEDUCT';".format(PRODUCT_ID),
    ))


def order_count():
    return int(sql("yichen_order", "select count(*) from t_order;"))


def hold_lock(seconds):
    """后台会话锁住库存行，模拟"下游卡住"。返回 Popen，脚本结束时不管它，会话自己 rollback。"""
    stmt = (
        "start transaction; "
        "select id from t_inventory where product_id = {} for update; "
        "select sleep({}); "
        "rollback;".format(PRODUCT_ID, seconds)
    )
    return subprocess.Popen(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "yichen_inventory", "-e", stmt],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def wait_ready(token, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        st, _ = http("GET", GATEWAY + "/api/inventory/{}".format(PRODUCT_ID), token=token, timeout=10)
        if st == 200:
            return True
        time.sleep(3)
    return False


def main():
    token = login()
    if not wait_ready(token):
        print("inventory 链路未就绪")
        sys.exit(1)
    reset()

    # A 基线
    st, body, cost = place(token, "baseline")
    order_no = (body.get("data") or {}).get("orderNo")
    if st == 200 and cost < 2.0:
        ok("A 基线下单", "{} 秒 status=200".format(round(cost, 2)))
        if order_no:
            http("POST", GATEWAY + "/api/orders/{}/cancel".format(order_no), token=token, body={})
            time.sleep(2)
    else:
        bad("A 基线下单", "{} 秒 status={}".format(round(cost, 2), st))
        return finish()

    stock_before = available()
    flows_before = deduct_flows()
    orders_before = order_count()

    # B 锁住库存行，模拟下游变慢
    print("锁住商品 {} 的库存行 {} 秒…".format(PRODUCT_ID, LOCK_SECONDS))
    holder = hold_lock(LOCK_SECONDS)
    time.sleep(2)  # 等锁真的加上

    st, body, cost = place(token, "slow")
    print("下游卡住时的下单：{} 秒，status={}，message={}".format(
        round(cost, 1), st, (body or {}).get("message", "")))
    # Feign read-timeout 5 秒，允许 1~4 秒抖动；超过 15 秒说明超时没生效
    if st >= 500 and 3.0 <= cost <= 15.0:
        ok("B 超时生效", "{} 秒返回 {}，没有等到 innodb 行锁超时".format(round(cost, 1), st))
    elif st >= 500 and cost > 15.0:
        bad("B 超时生效", "{} 秒才返回 {}，read-timeout 5000 没起作用".format(round(cost, 1), st))
    elif st == 200:
        bad("B 超时生效", "下游锁着还下单成功（{} 秒），说明根本没被阻塞".format(round(cost, 1)))
    else:
        bad("B 超时生效", "{} 秒 status={}".format(round(cost, 1), st))

    # C 这次失败没有产生订单
    orders_after_fail = order_count()
    if orders_after_fail == orders_before:
        ok("C 失败没留订单", "订单表 {} 条未变".format(orders_after_fail))
    else:
        bad("C 失败没留订单", "多了 {} 条订单".format(orders_after_fail - orders_before))

    # D 等锁释放，看 inventory 会不会把扣减做完
    wait = LOCK_SECONDS - 2 + 5
    print("等 {} 秒让锁会话结束…".format(wait))
    time.sleep(wait)
    try:
        holder.wait(timeout=10)
    except Exception:  # noqa: BLE001
        holder.kill()

    stock_after = available()
    flows_after = deduct_flows()
    orphan = sql(
        "yichen_order",
        "select count(*) from yichen_inventory.t_inventory_log l left join t_order o on l.order_no = o.order_no "
        "where l.product_id = {} and l.type = 'DEDUCT' and o.id is null;".format(PRODUCT_ID),
    )
    try:
        orphan_n = int(orphan.splitlines()[-1])
    except Exception:  # noqa: BLE001
        orphan_n = -1
    if orphan_n > 0:
        print("  当前孤儿流水（有 DEDUCT、无订单）共 {} 条".format(orphan_n))

    if stock_after == stock_before and flows_after == flows_before:
        ok("D 超时后服务端未提交", "库存 {} 流水 {} 都没变".format(stock_after, flows_after))
    else:
        bad(
            "D 超时后服务端未提交",
            "库存 {}→{}，DEDUCT 流水 {}→{}：order 已经超时放弃，inventory 还是把扣减做完了，"
            "这是一条孤儿流水（有扣减、无订单）".format(
                stock_before, stock_after, flows_before, flows_after),
        )

    # E 恢复后正常
    st, body, cost = place(token, "recover")
    order_no = (body.get("data") or {}).get("orderNo")
    if st == 200 and cost < 3.0:
        ok("E 恢复后下单正常", "{} 秒".format(round(cost, 2)))
        if order_no:
            http("POST", GATEWAY + "/api/orders/{}/cancel".format(order_no), token=token, body={})
    else:
        bad("E 恢复后下单正常", "{} 秒 status={}".format(round(cost, 2), st))

    reset()
    print("库存已恢复为 {}".format(START_STOCK))
    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())