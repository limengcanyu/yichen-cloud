#!/usr/bin/env python3
"""并发下单压测：验证库存不会被超卖，且失败原因必须是"库存不足"而不是"服务不可用"。

只依赖 python3 标准库。用线程屏障让所有请求在同一时刻发出，模拟真实抢购。

用法：
    python3 scripts/stress-order.py --stock 5                    # 20 并发抢 5 件
    python3 scripts/stress-order.py --stock 5 --concurrency 50
    python3 scripts/stress-order.py --stock 5 --base http://127.0.0.1:8088

判读方法：
    --stock 5 时，成功数必须正好是 5，其余必须是 409 + 业务码 3001（库存不足）。
    出现 503 说明下游异常被降级了，出现 200 多于 stock 说明超卖——这两种都是缺陷。

压测前需要自行把库存改成目标值并清缓存，脚本不改数据库，避免"用被测代码修改被测数据"：
    docker compose -f deploy/docker-compose.yml exec -T mysql \\
        mysql -uroot -pyichen123456 -e "update yichen_inventory.t_inventory set available=5, version=version+1 where product_id=1001"
    docker compose -f deploy/docker-compose.yml exec -T redis redis-cli DEL yichen:inventory:1001
"""

import argparse
import collections
import json
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

USERNAME = "admin"
PASSWORD = "admin123"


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
    except Exception as e:  # noqa: BLE001 - 压测里任何异常都要计数，不能中断
        return 0, {"raw": repr(e)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8088", help="网关地址")
    parser.add_argument("--concurrency", type=int, default=20, help="并发线程数")
    parser.add_argument("--stock", type=int, required=True, help="压测前的库存，用于校验预期成功数")
    parser.add_argument("--product-id", type=int, default=1001)
    parser.add_argument("--quantity", type=int, default=1, help="每单购买数量")
    args = parser.parse_args()

    status, body = http("POST", args.base + "/api/auth/login",
                        body={"username": USERNAME, "password": PASSWORD})
    if status != 200 or not body or body.get("code") != 200:
        print("登录失败: %s %s" % (status, body))
        return 2
    token = body["data"]["accessToken"]

    status, body = http("GET", "%s/api/inventory/%s" % (args.base, args.product_id), token=token)
    available = (body or {}).get("data", {}).get("available")
    print("压测前库存: %s" % available)
    if available != args.stock:
        print("库存与 --stock=%s 不一致，请先重置库存和缓存" % args.stock)
        return 2

    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(args.concurrency)

    def worker(index):
        idem = "stress-%s-%s" % (int(time.time()), uuid.uuid4().hex[:8])
        barrier.wait()  # 所有线程在同一时刻起跑，否则第一个请求早就扣完了
        started = time.time()
        code, resp = http(
            "POST", args.base + "/api/orders", token=token,
            body={"items": [{"productId": args.product_id, "quantity": args.quantity}]},
            headers={"X-Idempotency-Key": idem})
        cost = time.time() - started
        biz = (resp or {}).get("code")
        msg = (resp or {}).get("message", "")
        with lock:
            results.append({"http": code, "biz": biz, "msg": msg, "cost": cost, "index": index})

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(args.concurrency)]
    started = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    total = time.time() - started

    ok = [r for r in results if r["http"] == 200 and r["biz"] == 200]
    biz_codes = collections.Counter(r["biz"] for r in results if r not in ok)
    http_codes = collections.Counter(r["http"] for r in results)
    costs = sorted(r["cost"] for r in results)

    print("\n耗时总计 %.2fs  单请求 p50=%.2fs  max=%.2fs"
          % (total, costs[len(costs) // 2], costs[-1]))
    print("HTTP 分布: %s" % dict(http_codes))
    print("失败业务码分布: %s" % dict(biz_codes))
    for code, _ in biz_codes.most_common(3):
        sample = next(r for r in results if r["biz"] == code)
        print("  %s -> %s" % (code, sample["msg"]))

    status, body = http("GET", "%s/api/inventory/%s" % (args.base, args.product_id), token=token)
    after = (body or {}).get("data", {}).get("available")
    print("压测后库存: %s" % after)

    expect_ok = min(args.stock // args.quantity, args.concurrency)
    problems = []
    if len(ok) != expect_ok:
        problems.append("成功数 %d，期望 %d" % (len(ok), expect_ok))
    if after != args.stock - len(ok) * args.quantity:
        problems.append("库存 %s 与成功扣减不符（应剩 %d）"
                        % (after, args.stock - len(ok) * args.quantity))
    others = [r for r in results if r not in ok and r["biz"] != 3001]
    if others:
        problems.append("有 %d 个失败不是 3001（库存不足）: %s"
                        % (len(others), collections.Counter((r["http"], r["biz"]) for r in others)))

    print()
    if problems:
        for p in problems:
            print("[FAIL] " + p)
        return 1
    print("[PASS] %d 成功 / %d 库存不足，无超卖、无降级、失败原因准确"
          % (len(ok), args.concurrency - len(ok)))
    return 0


if __name__ == "__main__":
    sys.exit(main())