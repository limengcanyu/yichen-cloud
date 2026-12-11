#!/usr/bin/env python3
"""Redis 挂掉：查询要降级、下单要拒绝，不能全站 500。

改动前 RedisCacheHelper 所有方法都是裸调 StringRedisTemplate，Redis 一停，
库存/商品/用户查询全部抛 RedisConnectionFailureException → 500。
缓存本来是加速手段，挂了应该退化成"每次都查库"，而不是让交易链路停摆。

另一头也要守住：下单幂等和支付回调防重放都靠 Redis SETNX，这类"锁语义"在
Redis 不可用时必须失败（fail-closed），绝不能假装拿到锁——否则就是重复扣款。

脚本验的就是这两半：

    A 基线：查询 200 且写入缓存
    B Redis 停：库存查询仍然 200，值和数据库一致（降级查库）
    C Redis 停：商品详情仍然 200（商品缓存同样降级）
    D Redis 停：下单返回 503，而不是 500，更不是成功（幂等 fail-closed）
    E Redis 起：缓存被重新写入（key 存在、TTL 正常）
    F Redis 起：下单恢复 200

用法：
    python3 scripts/verify-redis-down.py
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
PRODUCT_ID = 1001
INVENTORY_KEY = "yichen:inventory:{}".format(PRODUCT_ID)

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
        timeout=60,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def redis(*args):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "redis", "redis-cli", *args],
        capture_output=True,
        text=True,
        timeout=60,
    )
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
        with urllib.request.urlopen(req, timeout=20) as resp:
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
        print("登录失败 status={}（Redis 停着也会影响登录，先确保基线可用）".format(st))
        sys.exit(1)
    return body["data"]["accessToken"]


def place_order(token, tag):
    return http(
        "POST",
        GATEWAY + "/api/orders",
        token=token,
        body={"items": [{"productId": PRODUCT_ID, "quantity": 1}]},
        headers={"X-Idempotency-Key": "redis-down-{}-{}".format(tag, int(time.time() * 1000))},
    )


def set_redis(state):
    r = subprocess.run([*COMPOSE, state, "redis"], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        print("{} redis 失败: {}".format(state, r.stderr.strip()))
        sys.exit(1)


def wait_redis_ready(timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if redis("PING") == "PONG":
            return True
        time.sleep(2)
    return False


def main():
    token = login()

    # A 基线
    redis("DEL", INVENTORY_KEY)
    st, body = http("GET", GATEWAY + "/api/inventory/{}".format(PRODUCT_ID), token=token)
    if st != 200:
        bad("A 基线查询", "status={}".format(st))
        return finish()
    if redis("EXISTS", INVENTORY_KEY) == "1":
        ok("A 基线查询写入缓存", "TTL={}".format(redis("TTL", INVENTORY_KEY)))
    else:
        bad("A 基线查询写入缓存", "key 不存在")

    # B/C/D Redis 停
    db_value = int(sql("yichen_inventory", "select available from t_inventory where product_id = {};".format(PRODUCT_ID)))
    print("停掉 redis…")
    set_redis("stop")
    time.sleep(3)  # 让连接池把坏连接暴露出来

    st, body = http("GET", GATEWAY + "/api/inventory/{}".format(PRODUCT_ID), token=token)
    got = (body.get("data") or {}).get("available")
    if st == 200 and got == db_value:
        ok("B Redis 停：库存查询降级查库", "status=200 available={}（DB 一致）".format(got))
    else:
        bad("B Redis 停：库存查询降级查库", "status={} 返回={} 数据库={}".format(st, got, db_value))

    st, body = http("GET", GATEWAY + "/api/products/{}".format(PRODUCT_ID), token=token)
    if st == 200:
        ok("C Redis 停：商品详情降级查库", "status=200")
    else:
        bad("C Redis 停：商品详情降级查库", "status={}".format(st))

    st, body = place_order(token, "down")
    if st == 503:
        ok("D Redis 停：下单 fail-closed", "status=503 {}".format(body.get("message", "")))
    else:
        bad("D Redis 停：下单 fail-closed", "status={}（期望 503，拿到别的说明幂等没守住或直接 500）".format(st))

    # E/F Redis 起
    print("恢复 redis…")
    set_redis("start")
    if not wait_redis_ready():
        bad("E Redis 恢复", "30 秒内 PING 不通")
        return finish()
    time.sleep(5)  # 给连接池重建一点时间

    redis("DEL", INVENTORY_KEY)
    st, _ = http("GET", GATEWAY + "/api/inventory/{}".format(PRODUCT_ID), token=token)
    ttl = redis("TTL", INVENTORY_KEY)
    if st == 200 and ttl.isdigit() and int(ttl) > 0:
        ok("E Redis 恢复：缓存重新写入", "TTL={}".format(ttl))
    else:
        bad("E Redis 恢复：缓存重新写入", "status={} TTL={}".format(st, ttl))

    st, body = place_order(token, "up")
    order_no = (body.get("data") or {}).get("orderNo")
    if st == 200:
        ok("F Redis 恢复：下单正常", "orderNo={}".format(order_no))
        # 取消掉，把库存还回去——这个脚本跑多轮不该让 1001 越来越少
        if order_no:
            http("POST", GATEWAY + "/api/orders/{}/cancel".format(order_no), token=token, body={})
    else:
        bad("F Redis 恢复：下单正常", "status={}".format(st))
    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())