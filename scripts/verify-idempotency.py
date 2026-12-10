#!/usr/bin/env python3
"""下单幂等验证：同一个 X-Idempotency-Key 不能下出两单，也不能把 key 占死。

客户端在超时、网络抖动、用户连点时会用同一个 key 重发。接口要保证：

1. 同一个 key 只产生一单（并发也一样），其余请求明确拒绝；
2. **失败的请求不能把 key 占住**——参数错误这种"重试也还是错"的情况除外，
   但用户改对了再复用 key，必须能成功；
3. 不同 key 之间互不干扰。

第 2 条是最容易写错的：如果先加锁、后校验入参，校验抛异常时锁还没进 try/catch，
就会被占到 TTL 结束（10 分钟）。这种缺陷在正常路径上完全看不出来，
只有"先发一个错请求、再用同一个 key 发对的"才会暴露。

用法：
    python3 scripts/verify-idempotency.py
"""

import argparse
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
MYSQL = ("docker", "compose", "-f", "deploy/docker-compose.yml", "exec", "-T", "mysql",
         "mysql", "-uroot", "-pyichen123456", "-N", "-B", "-e")


def http(method, url, token=None, body=None, headers=None, timeout=60):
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


def stock():
    out = subprocess.run(list(MYSQL) + ["select available from yichen_inventory.t_inventory "
                                        "where product_id=1001"], capture_output=True, text=True)
    return int(out.stdout.strip())


def order(token, key, quantity=1, base=None):
    return http("POST", (base or GATEWAY) + "/api/orders", token=token,
                body={"items": [{"productId": 1001, "quantity": quantity}]},
                headers={"X-Idempotency-Key": key})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=GATEWAY)
    parser.add_argument("--concurrency", type=int, default=20)
    args = parser.parse_args()
    base = args.base

    status, body = http("POST", base + "/api/auth/login",
                        body={"username": "admin", "password": "admin123"})
    if status != 200 or not (body or {}).get("data"):
        print("登录失败: %s %s" % (status, body))
        return 2
    token = body["data"]["accessToken"]

    # 库存不够时每一条断言都会以"重复提交/下单失败"的形式失败，看起来像幂等坏了，
    # 其实是用例的前置条件没满足。先挡住，别让误导性的结论浪费排查时间。
    need = args.concurrency + 10
    current = stock()
    if current < need:
        print("[环境] 商品 1001 剩余库存 %d，本用例至少需要 %d。先重置再跑：" % (current, need))
        print("  docker compose -f deploy/docker-compose.yml exec -T mysql mysql -uroot -pyichen123456 \\")
        print("    -e \"update yichen_inventory.t_inventory set available=200 where product_id=1001;\"")
        print("  docker compose -f deploy/docker-compose.yml exec -T redis redis-cli DEL yichen:inventory:1001")
        return 2

    failures = []

    # 场景 1：失败的请求不能把 key 占住
    print("场景 1：参数错误后，同一个 key 还能正常下单")
    key = "idem-recover-" + uuid.uuid4().hex[:10]
    s1, b1 = http("POST", base + "/api/orders", token=token,
                  body={"items": [{"productId": 1001, "quantity": 600},
                                  {"productId": 1001, "quantity": 600}]},
                  headers={"X-Idempotency-Key": key})
    print("  合并超限请求: %d %s" % (s1, (b1 or {}).get("message")))
    if s1 != 400:
        failures.append("场景1: 合并超限应该被拒，实际 %d" % s1)

    s2, b2 = order(token, key, base=base)
    print("  同 key 正常下单: %d %s" % (s2, (b2 or {}).get("message")))
    if s2 != 200:
        failures.append("场景1: 一次参数错误就把 key 锁死了（%d %s），"
                        "用户改对后仍下不了单" % (s2, (b2 or {}).get("message")))

    # 场景 2：同一个 key 第二次必须被拒，且不能扣第二份库存
    print("\n场景 2：同一个 key 重复提交")
    key = "idem-dup-" + uuid.uuid4().hex[:10]
    before = stock()
    s1, b1 = order(token, key, base=base)
    s2, b2 = order(token, key, base=base)
    after = stock()
    print("  第一次 %d，第二次 %d %s，库存 %d -> %d"
          % (s1, s2, (b2 or {}).get("message"), before, after))
    if s1 != 200:
        failures.append("场景2: 第一次下单就失败了 %d" % s1)
    if s2 != 409 or (b2 or {}).get("code") != 4003:
        failures.append("场景2: 重复提交应返回 409/4003，实际 %d/%s"
                        % (s2, (b2 or {}).get("code")))
    if after != before - 1:
        failures.append("场景2: 重复提交多扣了库存 %d -> %d" % (before, after))

    # 场景 3：同一个 key 并发打进来，只能成一单
    print("\n场景 3：同一个 key %d 并发" % args.concurrency)
    key = "idem-race-" + uuid.uuid4().hex[:10]
    before = stock()
    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(args.concurrency)

    def worker():
        barrier.wait()
        s, b = order(token, key, base=base)
        with lock:
            results.append({"http": s, "code": (b or {}).get("code"),
                            "orderNo": ((b or {}).get("data") or {}).get("orderNo")})

    threads = [threading.Thread(target=worker) for _ in range(args.concurrency)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok = [r for r in results if r["http"] == 200]
    rejected = [r for r in results if r["code"] == 4003]
    after = stock()
    order_nos = {r["orderNo"] for r in ok}
    print("  成功 %d 单（订单号 %s），被拒 %d，库存 %d -> %d"
          % (len(ok), sorted(order_nos), len(rejected), before, after))
    if len(ok) != 1:
        failures.append("场景3: 同一 key 并发应只成功 1 单，实际 %d 单" % len(ok))
    if len(order_nos) > 1:
        failures.append("场景3: 同一 key 产生了多个订单号 %s" % sorted(order_nos))
    if len(rejected) != args.concurrency - len(ok):
        failures.append("场景3: 其余请求应全部返回 4003，实际只拒了 %d" % len(rejected))
    if after != before - 1:
        failures.append("场景3: 库存应只减 1，实际 %d -> %d" % (before, after))

    # 场景 4：不同 key 之间不能互相干扰
    print("\n场景 4：不同 key 并发（互不影响）")
    before = stock()
    results = []
    lock2 = threading.Lock()
    barrier2 = threading.Barrier(args.concurrency)

    def worker2():
        k = "idem-multi-" + uuid.uuid4().hex[:12]
        barrier2.wait()
        s, b = order(token, k, base=base)
        with lock2:
            results.append({"http": s, "code": (b or {}).get("code")})

    threads = [threading.Thread(target=worker2) for _ in range(args.concurrency)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok2 = [r for r in results if r["http"] == 200]
    after = stock()
    print("  成功 %d / %d，库存 %d -> %d" % (len(ok2), args.concurrency, before, after))
    if len(ok2) != args.concurrency:
        failures.append("场景4: 不同 key 应全部成功，实际 %d/%d 成功: %s"
                        % (len(ok2), args.concurrency,
                           sorted({(r["http"], r["code"]) for r in results})))
    if after != before - len(ok2):
        failures.append("场景4: 库存应与成功单数一致 %d -> %d" % (before, after))

    print()
    if failures:
        for f in failures:
            print("[FAIL] " + f)
        return 1
    print("[PASS] 幂等：失败不占锁、重复被拒、并发只成一单、不同 key 互不影响")
    return 0


if __name__ == "__main__":
    sys.exit(main())