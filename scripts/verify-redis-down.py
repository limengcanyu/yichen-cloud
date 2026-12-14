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
    # CI 的日志匿名拉不到，annotation 是唯一能读到的失败细节
    print("::error::{} — {}".format(name, detail))


def wait_until(probe, timeout, interval=1.0):
    """反复探到成立为止，返回 (是否成立, 最后一次的描述, 耗时秒)。

    Redis 停/起之后，连接池暴露坏连接、重建连接都要时间，本地 3 秒够、CI 上不一定。
    原来写死 time.sleep(3)，慢机器上就会出现"本地绿、CI 红"的假红——被验证的语义
    （降级查库 / fail-closed / 缓存回写）没变，只是恢复窗口要留够。
    """
    start = time.time()
    detail = ""
    while True:
        good, detail = probe()
        if good or time.time() - start >= timeout:
            return good, detail, time.time() - start
        time.sleep(interval)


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


def wait_redis_down(timeout=60):
    """compose stop 返回不代表进程已经退出（端口还能连、连接池还持着老连接）。

    不等干净就直接断言"降级"会在 CI 上随机红：Redis 其实还活着，查询走缓存 200、
    下单也 200，D 项直接判死。这里两个条件都要满足：容器不是 running + PING 不通。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Status}}", "yichen-cloud-redis-1"],
            capture_output=True,
            text=True,
        )
        status = r.stdout.strip()
        if status != "running":
            try:
                if redis("PING") != "PONG":
                    print("    redis 容器={}，PING 已不通".format(status))
                    return True
            except Exception:  # noqa: BLE001  容器没了 redis-cli 也进不去，算不通
                print("    redis 容器={}，redis-cli 进不去".format(status))
                return True
        time.sleep(2)
    print("    redis 60 秒内没停干净")
    return False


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
    if not wait_redis_down():
        bad("Redis 停干净", "60 秒内没停干净，后面的降级断言不成立")
        set_redis("start")
        wait_redis_ready()
        return finish()

    def inventory_probe():
        st, body = http("GET", GATEWAY + "/api/inventory/{}".format(PRODUCT_ID), token=token)
        got = (body.get("data") or {}).get("available")
        return (st == 200 and got == db_value), "status={} available={}（数据库 {}）".format(st, got, db_value)

    def product_probe():
        st, _ = http("GET", GATEWAY + "/api/products/{}".format(PRODUCT_ID), token=token)
        return st == 200, "status={}".format(st)

    good, detail, cost = wait_until(inventory_probe, 45)
    (ok if good else bad)("B Redis 停：库存查询降级查库", "{}，等了 {:.1f} 秒".format(detail, cost))

    good, detail, cost = wait_until(product_probe, 45)
    (ok if good else bad)("C Redis 停：商品详情降级查库", "{}，等了 {:.1f} 秒".format(detail, cost))

    # D 只容忍一种瞬态：500（服务端还没把坏连接暴露出来就抛了别的异常）。200 立刻判死——
    # 那是真的没守住。503 是唯一正确答案。
    order_status = 0
    order_detail = ""
    # 500 是"服务端还没把坏连接暴露出来"的瞬态，给足 30 秒；503 一出现就停。
    for _ in range(10):
        order_status, body = place_order(token, "down")
        order_detail = "status={} {}".format(order_status, body.get("message", ""))
        if order_status != 500:
            break
        time.sleep(3)
    if order_status == 503:
        ok("D Redis 停：下单 fail-closed", order_detail)
    else:
        bad("D Redis 停：下单 fail-closed", "{}（期望 503）".format(order_detail))

    # E/F Redis 起
    print("恢复 redis…")
    set_redis("start")
    if not wait_redis_ready():
        bad("E Redis 恢复", "30 秒内 PING 不通")
        return finish()
    time.sleep(3)  # 给连接池重建一点时间（这一步之后仍会轮询，不靠它保证）

    redis("DEL", INVENTORY_KEY)

    def cache_back():
        st, _ = http("GET", GATEWAY + "/api/inventory/{}".format(PRODUCT_ID), token=token)
        ttl = redis("TTL", INVENTORY_KEY)
        good = st == 200 and ttl.isdigit() and int(ttl) > 0
        return good, "status={} TTL={}".format(st, ttl or "无")

    good, detail, cost = wait_until(cache_back, 45)
    (ok if good else bad)("E Redis 恢复：缓存重新写入", "{}，等了 {:.1f} 秒".format(detail, cost))

    placed = []

    def order_back():
        st, body = place_order(token, "up")
        order_no = (body.get("data") or {}).get("orderNo")
        if st == 200 and order_no:
            placed.append(order_no)
        return st == 200, "status={} orderNo={}".format(st, order_no or "无")

    good, detail, cost = wait_until(order_back, 40, interval=2)
    (ok if good else bad)("F Redis 恢复：下单正常", "{}，等了 {:.1f} 秒".format(detail, cost))
    # 取消掉，把库存还回去——这个脚本跑多轮不该让 1001 越来越少
    for order_no in placed:
        http("POST", GATEWAY + "/api/orders/{}/cancel".format(order_no), token=token, body={})
    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())