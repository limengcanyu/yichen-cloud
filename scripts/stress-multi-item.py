#!/usr/bin/env python3
"""交叉下单压测：两个订单商品相同、顺序相反，同时提交，验证库存侧不会死锁。

背景：整单扣减会按商品逐个更新库存行。订单 A 买 [1001, 1002]、订单 B 买 [1002, 1001]，
如果两条链路各自按入参顺序加锁，就会形成 1001→1002 与 1002→1001 的环，MySQL 抛死锁。
库存侧的 normalize() 用 TreeMap 排序把顺序固定成 productId 升序，理论上能避免。

但"理论上"不算数：这个脚本把顺序反过来打，让两拨请求同时进场，看实际会不会炸。

判据：
    1. 每一单都必须 200。出现 500/503 基本就是死锁被抛到调用方了；
    2. 两个商品的库存各减少「成功单数 × 每单件数」，不多不少；
    3. 库存服务日志里不能出现 Deadlock。

用法：
    python3 scripts/stress-multi-item.py
    python3 scripts/stress-multi-item.py --rounds 5 --concurrency 20
"""

import argparse
import collections
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

GATEWAY = "http://127.0.0.1:8088"
INVENTORY_CONTAINER = "yichen-cloud-inventory-service-1"
MYSQL = ("docker", "compose", "-f", "deploy/docker-compose.yml", "exec", "-T", "mysql",
         "mysql", "-uroot", "-pyichen123456", "-N", "-B", "-e")


def compose(*args):
    env = dict(os.environ, MYSQL_PORT=os.environ.get("MYSQL_PORT", "3307"))
    return subprocess.run(["docker", "compose", "-f", "deploy/docker-compose.yml"] + list(args),
                          capture_output=True, text=True, env=env)


def http(method, url, token=None, body=None, headers=None, timeout=30):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}
    except Exception as e:  # noqa: BLE001
        return 0, {"raw": repr(e)}


def stock(product_id):
    out = subprocess.run(list(MYSQL) + ["select available from yichen_inventory.t_inventory "
                                        "where product_id=%d" % product_id],
                         capture_output=True, text=True)
    return int(out.stdout.strip())


def reset_stock(product_ids, value):
    sets = ",".join("%d" % p for p in product_ids)
    subprocess.run(list(MYSQL) + ["update yichen_inventory.t_inventory set available=%d "
                                  "where product_id in (%s)" % (value, sets)],
                   capture_output=True, text=True)
    for p in product_ids:
        compose("exec", "-T", "redis", "redis-cli", "DEL", "yichen:inventory:%d" % p)


def deadlocks(since_seconds):
    out = subprocess.run(["docker", "logs", "--since", "%ds" % since_seconds, INVENTORY_CONTAINER],
                         capture_output=True, text=True)
    text = out.stdout + out.stderr
    return text.lower().count("deadlock")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=GATEWAY)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--stock", type=int, default=200, help="每轮开始时两个商品各自的库存")
    parser.add_argument("--product-a", type=int, default=1001)
    parser.add_argument("--product-b", type=int, default=1002)
    args = parser.parse_args()

    status, body = http("POST", args.base + "/api/auth/login",
                        body={"username": "admin", "password": "admin123"})
    if status != 200 or not (body or {}).get("data"):
        print("登录失败: %s %s" % (status, body))
        return 2
    token = body["data"]["accessToken"]

    a, b = args.product_a, args.product_b
    failures = []
    started_at = time.time()

    for round_no in range(args.rounds):
        reset_stock([a, b], args.stock)
        before = {a: stock(a), b: stock(b)}

        results = []
        lock = threading.Lock()
        barrier = threading.Barrier(args.concurrency)

        def worker(index):
            # 奇数号按 [A,B]、偶数号按 [B,A]，两拨同时进场
            items = ([(a, 1), (b, 1)] if index % 2 else [(b, 1), (a, 1)])
            payload = {"items": [{"productId": pid, "quantity": qty} for pid, qty in items]}
            barrier.wait()
            status, body = http("POST", args.base + "/api/orders", token=token, body=payload,
                                headers={"X-Idempotency-Key": "multi-%s-%s"
                                         % (round_no, uuid.uuid4().hex[:10])})
            with lock:
                results.append({"http": status, "code": (body or {}).get("code")})

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(args.concurrency)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        ok = [r for r in results if r["http"] == 200]
        others = [r for r in results if r not in ok]
        after = {a: stock(a), b: stock(b)}
        print("第 %d 轮：%d 单，成功 %d，库存 %s -> %s"
              % (round_no + 1, len(results), len(ok),
                 {a: before[a], b: before[b]}, {a: after[a], b: after[b]}))

        if others:
            failures.append("第 %d 轮有 %d 单失败: %s"
                            % (round_no + 1, len(others),
                               collections.Counter((r["http"], r["code"]) for r in others).most_common()))
        for pid in (a, b):
            expected = before[pid] - len(ok)
            if after[pid] != expected:
                failures.append("第 %d 轮商品 %d 库存应为 %d，实际 %d"
                                % (round_no + 1, pid, expected, after[pid]))

    dl = deadlocks(int(time.time() - started_at) + 10)
    if dl:
        failures.append("库存服务日志出现 %d 次 Deadlock" % dl)
    else:
        print("库存服务日志无 Deadlock")

    print()
    if failures:
        for f in failures:
            print("[FAIL] " + f)
        return 1
    print("[PASS] %d 轮 × %d 并发交叉下单：全部成功、库存扣减准确、无死锁"
          % (args.rounds, args.concurrency))
    return 0


if __name__ == "__main__":
    sys.exit(main())