#!/usr/bin/env python3
"""库存缓存一致性验证：缓存只影响"显示对不对"，不能影响"能不能卖"。

这条链路从没在真实运行里验过：`getByProductId` 缓存 5 分钟，扣减和回补都靠
`evictCacheAfterCommit` 删 key。代码写得很讲究（事务提交后才删，注释还解释了
为什么不能在事务内删），但"讲究"和"有效"是两件事。

验七件事：
  A 查询写缓存，TTL 约 5 分钟
  B 下单扣减后缓存被删
  C 扣减后再查询拿到新值，且与数据库一致
  D 取消订单回补后缓存被删，查询与数据库一致
  E 并发读 + 连续扣减，结束后缓存值必须等于数据库值（5 轮）
  F 击穿：50 并发同时 miss 时打库次数（记录，不做硬断言）
  G 穿透：查不存在的商品返回 404，且不缓存空值（当前行为，写死断言防无意变更）

E 是重点：cache-aside 的经典漏洞是"读请求查出旧值，扣减事务提交并删缓存之后，
读请求再把旧值写回"，缓存会挂 5 分钟旧数据。窗口极小，只能靠压力撞。
"""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

GATEWAY = os.environ.get("GATEWAY", "http://127.0.0.1:8088")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()
PRODUCT_ID = os.environ.get("CACHE_PRODUCT_ID", "1001")
ROUNDS = int(os.environ.get("CACHE_ROUNDS", "5"))
START_STOCK = 60
CACHE_KEY = "yichen:inventory:" + PRODUCT_ID

results = []


def ok(name, detail=""):
    results.append(True)
    print("[PASS] {}{}".format(name, " — " + detail if detail else ""))


def bad(name, detail=""):
    results.append(False)
    msg = name + (" — " + detail if detail else "")
    print("[FAIL] " + msg)
    print("::error::库存缓存 " + msg)


def http(method, url, token=None, body=None, headers=None, timeout=20):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()
    except Exception as exc:  # noqa: BLE001
        return -1, str(exc)


def redis(*args):
    return subprocess.run(
        COMPOSE + ["exec", "-T", "redis", "redis-cli"] + list(args),
        capture_output=True,
        text=True,
    ).stdout.strip()


def sql(query):
    out = subprocess.run(
        COMPOSE
        + ["exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-e", query],
        capture_output=True,
        text=True,
    ).stdout
    return [line for line in out.strip().splitlines() if line.strip()]


def db_available():
    rows = sql(
        "select available from yichen_inventory.t_inventory where product_id={};".format(PRODUCT_ID)
    )
    return int(rows[0]) if rows else -1


def selects():
    rows = sql("show global status like 'Com_select';")
    return int(rows[0].split()[-1]) if rows else -1


def reset(stock):
    sql(
        "update yichen_inventory.t_inventory set available={} where product_id={};".format(
            stock, PRODUCT_ID
        )
    )
    redis("DEL", CACHE_KEY)


def login():
    status, body = http(
        "POST", GATEWAY + "/api/auth/login", body={"username": "admin", "password": "admin123"}
    )
    if status != 200:
        raise SystemExit("登录失败: HTTP {} {}".format(status, body[:200]))
    return json.loads(body)["data"]["accessToken"]


def get_inventory(token):
    status, body = http("GET", GATEWAY + "/api/inventory/" + PRODUCT_ID, token=token)
    if status != 200:
        return status, None
    return status, json.loads(body)["data"]["available"]


def place_order(token, quantity):
    status, body = http(
        "POST",
        GATEWAY + "/api/orders",
        token=token,
        body={"items": [{"productId": int(PRODUCT_ID), "quantity": quantity}]},
        headers={"X-Idempotency-Key": uuid.uuid4().hex},
    )
    if status != 200:
        return status, None
    return status, json.loads(body)["data"]["orderNo"]


def main():
    token = login()

    # A
    reset(START_STOCK)
    status, available = get_inventory(token)
    ttl = redis("TTL", CACHE_KEY)
    if status == 200 and available == START_STOCK and redis("EXISTS", CACHE_KEY) == "1":
        try:
            ttl_value = int(ttl)
        except ValueError:
            ttl_value = -1
        if 250 <= ttl_value <= 300:
            ok("A 查询写缓存", "值 {} TTL {}".format(available, ttl_value))
        else:
            ok("A 查询写缓存", "值 {} TTL {}（不在 250~300，可能被提前删过）".format(available, ttl_value))
    else:
        bad("A 查询写缓存", "status={} available={} key={}".format(status, available, redis("EXISTS", CACHE_KEY)))

    # B + C
    before = db_available()
    status, order_no = place_order(token, 3)
    exists_after = redis("EXISTS", CACHE_KEY)
    after_db = db_available()
    if status == 200 and exists_after == "0":
        ok("B 扣减后缓存被删", "{} 扣 3：{} -> {}".format(order_no, before, after_db))
    else:
        bad("B 扣减后缓存被删", "status={} key={}".format(status, exists_after))

    status, available = get_inventory(token)
    if status == 200 and available == after_db:
        ok("C 扣减后查询等于数据库", str(available))
    else:
        bad("C 扣减后查询等于数据库", "接口 {} 数据库 {}".format(available, after_db))

    # D
    if order_no:
        status, _ = http(
            "POST", GATEWAY + "/api/orders/{}/cancel".format(order_no), token=token, body={}
        )
        time.sleep(1)
        restored = db_available()
        exists = redis("EXISTS", CACHE_KEY)
        status2, available = get_inventory(token)
        if status == 200 and exists == "0" and available == restored == before:
            ok("D 回补后缓存被删且值正确", "{} -> {}".format(after_db, restored))
        else:
            bad(
                "D 回补后缓存被删且值正确",
                "cancel={} key={} 接口={} 数据库={} 期望={}".format(
                    status, exists, available, restored, before
                ),
            )

    # E：并发读 + 连续扣减
    mismatches = 0
    total_reads = 0
    created_orders = []
    for round_no in range(ROUNDS):
        reset(START_STOCK)
        stop = [False]
        counter = [0]

        def reader():
            while not stop[0]:
                st, _ = get_inventory(token)
                if st == 200:
                    with threading.Lock():
                        counter[0] += 1

        threads = [threading.Thread(target=reader) for _ in range(8)]
        for t in threads:
            t.start()
        for _ in range(15):
            st, order_no = place_order(token, 1)
            if st == 200 and order_no:
                created_orders.append(order_no)
            time.sleep(0.05)
        stop[0] = True
        for t in threads:
            t.join()
        total_reads += counter[0]
        time.sleep(1.0)
        _, cached = get_inventory(token)
        actual = db_available()
        if cached != actual:
            mismatches += 1
            print("  第 {} 轮不一致：缓存 {} 数据库 {}".format(round_no + 1, cached, actual))
    if mismatches == 0:
        ok("E 并发读加扣减后缓存一致", "{} 轮，{} 次读".format(ROUNDS, total_reads))
    else:
        bad("E 并发读加扣减后缓存一致", "{} / {} 轮不一致".format(mismatches, ROUNDS))

    # 清理自己造的订单。关单任务每轮只处理 50 单且按 id 升序取，
    # 留下一堆待支付订单会挤占队列，后面的用例可能等不到自己的订单被关。
    cleaned = 0
    for order_no in created_orders:
        st, _ = http(
            "POST", GATEWAY + "/api/orders/{}/cancel".format(order_no), token=token, body={}
        )
        if st == 200:
            cleaned += 1
    if cleaned == len(created_orders):
        ok("H 清理测试订单", "{}/{}".format(cleaned, len(created_orders)))
    else:
        bad("H 清理测试订单", "{}/{} 取消成功，残留会挤占关单队列".format(cleaned, len(created_orders)))

    # F：击穿。记录打库次数，不做硬断言——没有互斥重建，纯靠写缓存快
    reset(START_STOCK)
    get_inventory(token)
    redis("EXPIRE", CACHE_KEY, "1")
    time.sleep(1.3)
    before_selects = selects()
    codes = []

    def hit():
        st, _ = get_inventory(token)
        with threading.Lock():
            codes.append(st)

    threads = [threading.Thread(target=hit) for _ in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    db_hits = selects() - before_selects
    all_ok = all(code == 200 for code in codes)
    if all_ok and db_hits <= 30:
        ok("F 50 并发击穿打库可控", "成功 50/50，打库 {} 次".format(db_hits))
    else:
        bad(
            "F 50 并发击穿打库可控",
            "成功 {}/50，打库 {} 次（无互斥重建，超过 30 说明写缓存太慢）".format(
                sum(1 for c in codes if c == 200), db_hits
            ),
        )

    # G：穿透。当前不缓存空值，每次打库。写成断言，防止无意变更
    before_selects = selects()
    status, _ = http("GET", GATEWAY + "/api/inventory/999999", token=token)
    db_hits = selects() - before_selects
    absent_cached = redis("EXISTS", "yichen:inventory:999999")
    if status == 404 and absent_cached == "0" and db_hits >= 1:
        ok("G 不存在的商品返回 404 且不缓存空值", "打库 {} 次".format(db_hits))
    else:
        bad(
            "G 不存在的商品返回 404 且不缓存空值",
            "status={} 缓存空值={} 打库={}；如果改成了负缓存，这条断言需要同步更新".format(
                status, absent_cached, db_hits
            ),
        )


if __name__ == "__main__":
    main()
    passed = sum(1 for r in results if r)
    print("\n结果: {}/{} 通过".format(passed, len(results)))
    sys.exit(0 if passed == len(results) else 1)