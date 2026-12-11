#!/usr/bin/env python3
"""故障注入：把库存服务停掉，验证三件事，然后恢复。

1. 用户看到的是 503「库存服务暂不可用」，不是 500、不是超时、不是假成功；
2. 连续失败后熔断器真的打开（日志出现 CircuitBreaker is OPEN），响应变成快速拒绝；
3. 库存一件都不能被扣掉——下游不可用时宁可卖不出去，也不能少卖/超卖。

最后把服务拉起来，验证熔断开环后能自动恢复，不需要人工重启 order-service。

判据是"日志里出现 OPEN"而不是"耗时变短"：容器停掉后连接本来就是 refused，
即使没有熔断也很快，只看耗时会被误导。

用法：
    python3 scripts/verify-degrade.py
    python3 scripts/verify-degrade.py --rounds 20 --compose deploy/docker-compose.yml

无论成功失败，脚本结束前都会尝试把库存服务重新拉起来。
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

GATEWAY = "http://127.0.0.1:8088"
ORDER_CONTAINER = "yichen-cloud-order-service-1"
INVENTORY_CONTAINER = "yichen-cloud-inventory-service-1"
MYSQL = ("docker", "compose", "-f", "deploy/docker-compose.yml", "exec", "-T", "mysql",
         "mysql", "-uroot", "-pyichen123456", "-N", "-B", "-e")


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


def compose(compose_file, *args):
    # 沿用调用方的 MYSQL_PORT（本机 3307，CI 默认 3306），
    # 保证脚本操作的 composes 项目与当前运行中的栈是同一套。
    env = dict(os.environ, MYSQL_PORT=os.environ.get("MYSQL_PORT", "3307"))
    return subprocess.run(["docker", "compose", "-f", compose_file] + list(args),
                          capture_output=True, text=True, env=env)


def stock():
    out = subprocess.run(list(MYSQL) + ["select available from yichen_inventory.t_inventory "
                                        "where product_id=1001"], capture_output=True, text=True)
    return int(out.stdout.strip())


def healthy(container, timeout=150):
    deadline = time.time() + timeout
    while time.time() < deadline:
        out = subprocess.run(["docker", "inspect", "--format", "{{.State.Health.Status}}", container],
                             capture_output=True, text=True)
        if out.stdout.strip() == "healthy":
            return True
        time.sleep(3)
    return False


def place_order(token, tag, base=GATEWAY):
    return http("POST", base + "/api/orders", token=token,
                body={"items": [{"productId": 1001, "quantity": 1}]},
                headers={"X-Idempotency-Key": "degrade-%s-%s" % (tag, uuid.uuid4().hex[:10])})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=GATEWAY)
    parser.add_argument("--rounds", type=int, default=18, help="停服期间打多少次（要超过熔断最小调用数）")
    parser.add_argument("--compose", default="deploy/docker-compose.yml")
    args = parser.parse_args()

    base = args.base

    status, body = http("POST", base + "/api/auth/login",
                        body={"username": "admin", "password": "admin123"})
    if status != 200 or not (body or {}).get("data"):
        print("登录失败: %s %s" % (status, body))
        return 2
    token = body["data"]["accessToken"]

    failures = []
    try:
        before = stock()
        status, body = place_order(token, "baseline", base)
        if status != 200:
            print("[FAIL] 基线下单就没成功，先排查环境: %s %s" % (status, body))
            return 1
        after_baseline = stock()
        print("基线：下单 200，库存 %d -> %d" % (before, after_baseline))

        print("\n停掉库存服务…")
        compose(args.compose, "stop", "inventory-service")
        stopped_at = time.time()

        results = []
        for i in range(args.rounds):
            started = time.time()
            status, body = place_order(token, "down%d" % i, base)
            results.append({
                "http": status,
                "code": (body or {}).get("code"),
                "message": ((body or {}).get("message") or "")[:40],
                "cost": time.time() - started,
            })

        codes = sorted({(r["http"], r["code"]) for r in results})
        print("停服期间 %d 次下单，响应分布 %s" % (len(results), codes))
        costs = sorted(r["cost"] for r in results)
        print("耗时 p50 %.0fms  max %.0fms" % (costs[len(costs) // 2] * 1000, costs[-1] * 1000))

        not_503 = [r for r in results if r["http"] != 503 or r["code"] != 503]
        if not_503:
            failures.append("%d 次响应不是 503: %s"
                            % (len(not_503), sorted({(r["http"], r["code"]) for r in not_503})))
        bad_msg = [r for r in results if "库存服务暂不可用" not in r["message"]]
        if bad_msg:
            failures.append("%d 次提示语不是库存服务不可用: %s"
                            % (len(bad_msg), sorted({r["message"] for r in bad_msg})))

        still = stock()
        if still != after_baseline:
            failures.append("停服期间库存被改动了：%d -> %d（下游不可用时不能扣库存）"
                            % (after_baseline, still))
        else:
            print("库存未被扣减，仍是 %d" % still)

        # 熔断证据只能从日志里拿：容器停掉后连接本来就 refused，光看耗时会被误导
        since = int(time.time() - stopped_at) + 5
        logs = subprocess.run(["docker", "logs", "--since", "%ds" % since, ORDER_CONTAINER],
                              capture_output=True, text=True)
        opened = logs.stdout.count("is OPEN") + logs.stderr.count("is OPEN")
        if opened == 0:
            failures.append("日志里没有出现 CircuitBreaker is OPEN，熔断没生效")
        else:
            print("熔断器打开 %d 次（日志 CircuitBreaker is OPEN）" % opened)

        print("\n恢复库存服务…")
        compose(args.compose, "start", "inventory-service")
    finally:
        # 任何情况下都不能把环境留在"库存服务已停"的状态
        compose(args.compose, "start", "inventory-service")

    if not healthy(INVENTORY_CONTAINER):
        failures.append("库存服务 150 秒内没恢复 healthy")
    else:
        # 原来是先干等 12 秒（等熔断器 OPEN 冷却 10 秒转 HALF_OPEN）再试探。
        # 但上面「等库存服务 healthy」本身就要十几秒，这段时间熔断器已经在冷却了，
        # 再叠加 12 秒是重复等待——实测恢复后第 1 次试探就成功了。
        # 改成直接试探、被拒就退避重试，总预算 30 秒，语义比死等更贴合真实调用方。
        recovered = None
        attempt = 0
        deadline = time.time() + 30
        while time.time() < deadline:
            attempt += 1
            status, body = place_order(token, "up%d" % attempt, base)
            if status == 200:
                recovered = status
                break
            time.sleep(3)
        if recovered is None:
            failures.append("库存恢复后 30 秒内下单仍失败，熔断没自动闭合: %s %s" % (status, body))
        else:
            print("恢复后下单 200（第 %d 次试探成功），熔断自动闭合" % attempt)

    print()
    if failures:
        for f in failures:
            print("[FAIL] " + f)
        return 1
    print("[PASS] 下游不可用 → 503 快速失败 → 熔断打开 → 恢复后自动闭合，库存全程未被误扣")
    return 0


if __name__ == "__main__":
    sys.exit(main())