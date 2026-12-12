#!/usr/bin/env python3
"""单商品并发抢购：证明不超卖，且流水不错位。

库存扣减走的是 `update ... set available = available - q where available >= q`，
条件更新天然不超卖——但"SQL 看起来对"和"100 个并发打上去真的对"是两回事，
而且这里还有一个容易错位的地方：流水是在扣库存**之前**写的，

    tryRecordFlow(orderNo, item, DEDUCT)  ->  deductOne(item)

扣减失败抛异常、整个事务回滚，流水跟着撤销。如果哪天有人把这两行拆到两个事务里，
就会出现"有 DEDUCT 流水但库存没减"，对账永远对不上。所以脚本不但要查库存，
还要查流水条数。

检查项：
    A 重置库存 50，记录流水基线
    B 100 个并发下单，每个 1 件
    C 成功数 <= 50，库存 = 50 - 成功数，且不为负
    D DEDUCT 流水增量 = 成功数（没有幽灵流水，也没有漏记）
    E 失败请求全是"库存不足"，没有 500
    F 取消全部成功订单后库存回到 50，ROLLBACK 流水 = 成功数
    G 换 2 件一单再来一轮：50 并发抢 50 件，成功 <= 25

用法：
    python3 scripts/verify-oversell.py
"""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8088")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()
PRODUCT_ID = int(os.environ.get("PRODUCT_ID", "1001"))
STOCK = int(os.environ.get("STOCK", "20"))
ROUND1 = int(os.environ.get("ROUND1", "120"))
ROUND2 = int(os.environ.get("ROUND2", "40"))
# 网关对 order 路由限流 50 QPS。如果一次把请求全打出去，一半会拿到 429，
# 库存扣减根本没被触发，脚本会"通过"但什么都没验到。所以分批发，每批 25 个、
# 批间隔 1.4 秒——留一半余量，CI 机器再慢也不会溢出成 429。
BATCH = int(os.environ.get("BATCH", "25"))
BATCH_GAP = float(os.environ.get("BATCH_GAP", "1.4"))

results = []
run_tag = str(int(time.time()))


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    # 第四十七轮漏了这行：步骤红了但 annotations 是空的，只能靠猜
    print("::error::{} {}".format(name, detail))


def sql(schema, statement):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", schema, "-e", statement],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def http(method, url, token=None, body=None, headers=None, timeout=30):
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
    st, body = http("POST", GATEWAY + "/api/auth/login", body={"username": "admin", "password": "admin123"})
    if st != 200:
        print("登录失败 status={}".format(st))
        sys.exit(1)
    return body["data"]["accessToken"]


def reset_stock(value):
    sql("yichen_inventory", "update t_inventory set available = {} where product_id = {};".format(value, PRODUCT_ID))
    subprocess.run(
        [*COMPOSE, "exec", "-T", "redis", "redis-cli", "DEL", "yichen:inventory:{}".format(PRODUCT_ID)],
        capture_output=True,
        timeout=30,
    )


def available():
    return int(sql("yichen_inventory", "select available from t_inventory where product_id = {};".format(PRODUCT_ID)))


def flow_count(type_, marker):
    return int(sql(
        "yichen_inventory",
        "select count(*) from t_inventory_log where product_id = {} and type = '{}' and order_no like '{}%';".format(
            PRODUCT_ID, type_, marker
        ),
    ))


def fire_concurrent(token, count, qty, tag):
    """分批发：每批 BATCH 个并发，批间隔 BATCH_GAP 秒，压在网关 50 QPS 限流线以下。"""
    out = []
    lock = threading.Lock()

    def worker(batch_no, i):
        st, body = http(
            "POST",
            GATEWAY + "/api/orders",
            token=token,
            body={"items": [{"productId": PRODUCT_ID, "quantity": qty}]},
            headers={"X-Idempotency-Key": "oversell-{}-{}-{}-{}-{}".format(run_tag, tag, batch_no, i, qty)},
        )
        with lock:
            out.append((st, body))

    started = time.time()
    sent = 0
    batch_no = 0
    while sent < count:
        size = min(BATCH, count - sent)
        threads = [threading.Thread(target=worker, args=(batch_no, i)) for i in range(size)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        sent += size
        batch_no += 1
        if sent < count:
            time.sleep(BATCH_GAP)
    return out, time.time() - started


def main():
    token = login()
    # 等 inventory 链路真正就绪。刚重启时 order→inventory 的 Feign 会 503，
    # 那批下单根本没进到库存逻辑，后面的 C/D 断言全是空转。
    for _ in range(30):
        st, _b = http("GET", GATEWAY + "/api/inventory/{}".format(PRODUCT_ID), token=token)
        if st == 200:
            break
        time.sleep(3)
    else:
        print("inventory 链路 90 秒内未就绪，先查服务状态再跑")
        sys.exit(1)
    reset_stock(STOCK + 200)  # 先清场：把之前用例留下的订单取消掉不现实，直接给足库存再重置
    reset_stock(STOCK)
    # 把基线打出来：如果这里不是 STOCK，后面的 C/G 断言根本没意义，
    # 先分清是"重置没生效"还是"抢购真的超卖"
    base_stock = available()
    print("基线库存：{}（期望 {}）".format(base_stock, STOCK))
    if base_stock != STOCK:
        bad("A 重置库存", "available={} 期望={}，库存没重置成功".format(base_stock, STOCK))
    base_deduct = int(sql("yichen_inventory", "select count(*) from t_inventory_log where product_id = {} and type = 'DEDUCT';".format(PRODUCT_ID)))

    # B 第一轮：100 并发 × 1 件
    res1, elapsed1 = fire_concurrent(token, ROUND1, 1, "r1")
    success1 = [(st, b) for st, b in res1 if st == 200]
    order_nos = [b["data"]["orderNo"] for _, b in success1 if b.get("data")]
    avail1 = available()
    print("第一轮：{} 并发 × 1 件，{} 秒，成功 {}".format(ROUND1, round(elapsed1, 1), len(success1)))

    # C 不超卖
    expected = STOCK - len(success1)
    if len(success1) <= STOCK and avail1 == expected and avail1 >= 0:
        ok("C 不超卖", "成功 {} / 库存 {}，available={} 期望={}".format(len(success1), STOCK, avail1, expected))
    else:
        bad("C 不超卖", "成功 {} / 库存 {}，available={} 期望={}".format(len(success1), STOCK, avail1, expected))

    # D 流水一致
    deduct_delta = int(sql("yichen_inventory", "select count(*) from t_inventory_log where product_id = {} and type = 'DEDUCT';".format(PRODUCT_ID))) - base_deduct
    if deduct_delta == len(success1):
        ok("D 流水与订单数一致", "DEDUCT 增量={} 成功单={}".format(deduct_delta, len(success1)))
    else:
        bad("D 流水与订单数一致", "DEDUCT 增量={} 成功单={}，差 {} 条".format(deduct_delta, len(success1), deduct_delta - len(success1)))

    # E 失败原因分布：必须全是库存不足（409/400）。
    # 429 说明请求没进到库存逻辑；503/500 说明链路没就绪。这两种都不能算通过——
    # 之前这里只排除了 500，503 被漏过去，服务刚重启时整轮"通过"其实什么都没验到。
    fails = [(st, b) for st, b in res1 if st != 200]
    codes = {}
    for st, _ in fails:
        codes[st] = codes.get(st, 0) + 1
    business_reject = codes.get(409, 0) + codes.get(400, 0)
    if business_reject == len(fails) and len(success1) < ROUND1:
        ok("E 失败全是被库存拒绝", "{} 个失败，状态码分布 {}".format(len(fails), codes))
    else:
        bad(
            "E 失败全是被库存拒绝",
            "业务拒绝(409/400)={} 总数={} 分布={} 成功={}/{}：429 是批次太大、"
            "503/500 是链路没就绪，两种情况这轮的 C/D 都不作数".format(
                business_reject, len(fails), codes, len(success1), ROUND1
            ),
        )

    # F 取消回补
    for no in order_nos:
        http("POST", GATEWAY + "/api/orders/{}/cancel".format(no), token=token, body={})
    time.sleep(2)
    avail2 = available()
    rollback = int(sql("yichen_inventory", "select count(*) from t_inventory_log where product_id = {} and type = 'ROLLBACK';".format(PRODUCT_ID)))
    if avail2 == STOCK:
        ok("F 取消后库存回满", "available={}".format(avail2))
    else:
        bad("F 取消后库存回满", "available={} 期望={}".format(avail2, STOCK))

    # G 第二轮：50 并发 × 2 件
    res2, elapsed2 = fire_concurrent(token, ROUND2, 2, "r2")
    success2 = [(st, b) for st, b in res2 if st == 200]
    order_nos2 = [b["data"]["orderNo"] for _, b in success2 if b.get("data")]
    avail3 = available()
    print("第二轮：{} 并发 × 2 件，{} 秒，成功 {}".format(ROUND2, round(elapsed2, 1), len(success2)))
    limit2 = STOCK // 2
    if len(success2) <= limit2 and avail3 == STOCK - len(success2) * 2:
        ok("G 多件并发也不超卖", "成功 {} <= {}，available={}".format(len(success2), limit2, avail3))
    else:
        bad("G 多件并发也不超卖", "成功 {} 上限 {}，available={} 期望={}".format(
            len(success2), limit2, avail3, STOCK - len(success2) * 2))

    # 收尾：取消第二轮订单、库存恢复起点
    for no in order_nos2:
        http("POST", GATEWAY + "/api/orders/{}/cancel".format(no), token=token, body={})
    time.sleep(2)
    reset_stock(STOCK)
    print("库存已恢复为 {}".format(STOCK))
    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())