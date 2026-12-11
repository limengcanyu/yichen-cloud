#!/usr/bin/env python3
"""超时关单吞吐：积压一多，旧实现每轮只关 50 单就卡住了。

OrderTimeoutCloseJob 原来是「每轮取 50 单、按 id 升序、只处理一批」，配合
initial-delay 45s + fixedDelay 60s，吞吐上限 3000 单/小时。积压一多，库存迟迟
不释放，等于变相压库存；测试里也表现为后面的用例等不到自己的订单被关。

现在改成一轮多批（10 批 × 50 单）+ 20 秒时间预算 + id 游标翻页。这个脚本验的是：
造 N 个已超时的待支付订单，一轮关单任务应该把它们全部关掉，而不是只关 50 个。

用法：
    python3 scripts/verify-close-throughput.py
    BACKLOG=120 python3 scripts/verify-close-throughput.py   # CI 用小一点的量

依赖本地全栈（docker compose 起的 7 个服务）和 admin 账号。
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8088")
BACKLOG = int(os.environ.get("BACKLOG", "200"))
START_STOCK = 60
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()
DB = "yichen_order"
PRODUCT_ID = 1001

results = []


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


def http(method, url, token=None, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except Exception:  # noqa: BLE001
        return 0, {}


def login():
    st, body = http("POST", GATEWAY + "/api/auth/login", body={"username": "admin", "password": "admin123"})
    if st != 200:
        print("登录失败 status={}".format(st))
        sys.exit(1)
    return body["data"]["accessToken"]


def place(token, i):
    st, body = http(
        "POST",
        GATEWAY + "/api/orders",
        token=token,
        body={"items": [{"productId": PRODUCT_ID, "quantity": 1}]},
        headers={"X-Idempotency-Key": "close-throughput-{}-{}".format(int(time.time()), i)},
    )
    if st != 200:
        return None
    return body.get("data", {}).get("orderNo")


def count_by_status():
    rows = sql(DB, "select status, count(*) from t_order group by status;")
    out = {}
    for line in rows.splitlines():
        parts = line.split("\t")
        if len(parts) == 2:
            out[parts[0]] = int(parts[1])
    return out


def main():
    token = login()

    # 库存要够 BACKLOG 单，结束后恢复
    sql("yichen_inventory", "update t_inventory set available = {} where product_id = {};".format(BACKLOG + 200, PRODUCT_ID))
    subprocess.run(
        [*COMPOSE, "exec", "-T", "redis", "redis-cli", "DEL", "yichen:inventory:{}".format(PRODUCT_ID)],
        capture_output=True,
        timeout=60,
    )

    before = count_by_status()
    print("造 {} 个超时未支付订单…".format(BACKLOG))
    order_nos = []
    for i in range(BACKLOG):
        no = place(token, i)
        if no:
            order_nos.append(no)
    if len(order_nos) < BACKLOG:
        bad("A 造单", "{}/{} 成功，后面对比没意义".format(len(order_nos), BACKLOG))
        return finish()
    ok("A 造单", "{} 单".format(len(order_nos)))

    # 挪到 16 分钟前，越过默认 15 分钟阈值
    ids = ",".join("'{}'".format(n) for n in order_nos)
    sql(DB, "update t_order set create_time = now() - interval 16 minute where order_no in ({});".format(ids))

    pending = count_by_status().get("PENDING_PAYMENT", 0)
    print("当前待支付 {} 单，关单任务下一轮启动（最多等 60 秒）…".format(pending))

    # 关单任务每轮 10 批，200 单理论上一轮跑完；给 100 秒观察窗口
    deadline = time.time() + 100
    start = time.time()
    closed = 0
    while time.time() < deadline:
        time.sleep(5)
        after = count_by_status()
        closed = after.get("CANCELLED", 0) - before.get("CANCELLED", 0)
        if closed >= BACKLOG:
            break
    elapsed = time.time() - start

    if closed >= BACKLOG:
        ok("B 一轮内全部关闭", "{} 单，{} 秒（旧实现 50 单/轮，需要 {} 轮）".format(
            closed, int(elapsed), (BACKLOG + 49) // 50))
    else:
        bad("B 一轮内全部关闭", "只关了 {}/{} 单，{} 秒".format(closed, BACKLOG, int(elapsed)))

    # 库存必须全部补回：每单 1 件
    time.sleep(3)
    available = int(sql("yichen_inventory", "select available from t_inventory where product_id = {};".format(PRODUCT_ID)))
    expected = BACKLOG + 200
    if available == expected:
        ok("C 库存全部回补", "available={}".format(available))
    else:
        bad("C 库存全部回补", "available={} 期望={}，有 {} 件没补回".format(available, expected, expected - available))

    # 恢复库存到脚本开始前的值，别影响后面的用例
    sql("yichen_inventory", "update t_inventory set available = {} where product_id = {};".format(START_STOCK, PRODUCT_ID))
    subprocess.run(
        [*COMPOSE, "exec", "-T", "redis", "redis-cli", "DEL", "yichen:inventory:{}".format(PRODUCT_ID)],
        capture_output=True,
        timeout=60,
    )
    print("库存已恢复为 {}".format(START_STOCK))
    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())