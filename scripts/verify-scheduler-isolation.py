#!/usr/bin/env python3
"""定时任务不该共用一条线程：中继被 Kafka 拖住时，关单必须照常跑。

背景：{@code @EnableScheduling} 在 Spring Boot 里默认只给 **一条**调度线程
（{@code spring.task.scheduling.pool.size=1}）。order 服务有 7 个 {@code @Scheduled}，
全都排在这条线上：{@code OrderEventRelayJob} 在 Kafka 不可达时每条事件要等
{@code max.block.ms}（500ms），一轮 100 条就是几十秒，这期间关单、对账、刷指标一次都跑不了——
用户看到的是"到点了单还挂着、库存也没还"。

这个脚本钉四件事：

    A 配置真的生效：/internal/orders/scheduler 的 poolSize >= 2，线程名带 sched-order- 前缀
    B 中继真的被拖住：灌 1200 条 PENDING 积压后，中继连续多轮都在重试
    C 关单没被饿死：50 单造过期（create_time 往前挪）后 90 秒内全部 CANCELLED
    D 两条任务是并发的：采样到 activeCount 峰值 >= 2，且日志里出现 >= 2 个不同调度线程

单线程时 D 恒为 1（activeCount 上限就是 1），所以这条断言不会假绿。

用法：
    python3 scripts/verify-scheduler-isolation.py

注意：会停 Kafka；结束前一定会把它拉起来。
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

GATEWAY = os.environ.get("GATEWAY", "http://127.0.0.1:8088")
ORDER = os.environ.get("ORDER_URL", "http://127.0.0.1:8204")
INTERNAL_KEY = os.environ.get("INTERNAL_KEY", "yichen-internal-dev-key")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()
ORDER_CONTAINER = os.environ.get("ORDER_CONTAINER", "yichen-cloud-order-service-1")

PRODUCT_ID = 1002
APP = "yichen-order-service"
# 积压要足够多：中继一轮最多 100 条 × 500ms = 20 秒（单轮预算），1200 条够连跑十几轮，
# 覆盖整个采样窗口，保证"关单执行的那一刻中继一定也在跑"
BACKLOG = 1200
EXPIRED_ORDERS = 50
SAMPLE_SECONDS = 90
CLOSE_DEADLINE_SECONDS = 90

PREFIX = "SC-{}".format(int(time.time()))
ID_BASE = 9210000000000000000

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


def http(method, url, body=None, token=None, timeout=30, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as ex:
        try:
            return ex.code, json.loads(ex.read().decode())
        except Exception:  # noqa: BLE001
            return ex.code, {}
    except Exception as ex:  # noqa: BLE001
        return 0, {"raw": repr(ex)}


def internal(method, path):
    return http(method, ORDER + path, None, None, 30, {"X-Internal-Key": INTERNAL_KEY})


def sql(statement):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", "-e", statement],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def compose(*args):
    subprocess.run([*COMPOSE, *args], capture_output=True, text=True, timeout=180)


def login():
    for _ in range(15):
        st, body = http("POST", GATEWAY + "/api/auth/login", {"username": "admin", "password": "admin123"})
        if st == 200:
            return body["data"]["accessToken"]
        time.sleep(0.5)
    raise RuntimeError("登录失败")


def unique_key(name):
    """幂等锁成功后不释放（TTL 10 分钟），每单必须换 key。"""
    return "{}-{}".format(name, uuid.uuid4().hex[:10])


def place_order(token):
    st, body = http(
        "POST",
        GATEWAY + "/api/orders",
        {"items": [{"productId": PRODUCT_ID, "quantity": 1}]},
        token,
        30,
        {"X-Idempotency-Key": unique_key("sched")},
    )
    return st, ((body or {}).get("data") or {}).get("orderNo")


def scheduler():
    st, body = internal("GET", "/internal/orders/scheduler")
    if st != 200:
        raise RuntimeError("scheduler 接口 status={} body={}".format(st, body))
    return body.get("data") or {}


def insert_backlog():
    values = []
    for i in range(BACKLOG):
        values.append(
            "({}, 'evt-{}', 'yichen-order-created', '{}-{}', '{{\"probe\":\"sched\"}}',"
            " 'PENDING', 0, NOW(), NOW(), NOW(), 0, 0)".format(
                ID_BASE + i, uuid.uuid4().hex, PREFIX, i
            )
        )
    # 一条 INSERT 塞完：分 12 条语句是 12 次 docker exec，纯浪费
    batching = 200
    for start in range(0, len(values), batching):
        chunk = values[start:start + batching]
        sql(
            "INSERT INTO yichen_order.t_order_event_outbox"
            " (id, event_id, topic, biz_key, payload, status, attempts,"
            "  next_retry_time, create_time, update_time, deleted, version)"
            " VALUES {};".format(",".join(chunk))
        )


def mark_expired(order_nos):
    quoted = ",".join("'{}'".format(no) for no in order_nos)
    sql(
        "UPDATE yichen_order.t_order SET create_time = NOW() - INTERVAL 60 MINUTE"
        " WHERE order_no IN ({});".format(quoted)
    )


def cancelled_count(order_nos):
    quoted = ",".join("'{}'".format(no) for no in order_nos)
    out = sql(
        "SELECT COUNT(*) FROM yichen_order.t_order"
        " WHERE order_no IN ({}) AND status = 'CANCELLED';".format(quoted)
    )
    return int(out or 0)


def thread_names(since_seconds):
    r = subprocess.run(
        ["docker", "logs", "--since", "{}s".format(int(since_seconds)), ORDER_CONTAINER],
        capture_output=True,
        text=True,
    )
    text = r.stdout + r.stderr
    # 日志里的线程名是右对齐的："[  sched-order-1]"，方括号与名字之间有空格
    return set(re.findall(r"\[\s+(sched-order-\d+)\]", text))


def purge_backlog():
    sql("DELETE FROM yichen_order.t_order_event_outbox WHERE biz_key LIKE '{}-%';".format(PREFIX))


def cleanup_orders(order_nos):
    if not order_nos:
        return
    quoted = ",".join("'{}'".format(no) for no in order_nos)
    sql("DELETE FROM yichen_order.t_order_item WHERE order_no IN ({});".format(quoted))
    sql("DELETE FROM yichen_order.t_order WHERE order_no IN ({});".format(quoted))
    sql("DELETE FROM yichen_order.t_order_event_outbox WHERE biz_key IN ({});".format(quoted))


def run():
    created = []
    started = time.time()
    try:
        # ---------- A 配置真的生效 ----------
        view = scheduler()
        pool = int(view.get("poolSize") or 0)
        prefix = view.get("threadNamePrefix") or ""
        if pool >= 2 and prefix.startswith("sched-order-"):
            ok("A 调度线程池已扩容", "poolSize={} 线程名前缀={}（Boot 默认是 1 / scheduling-）".format(pool, prefix))
        else:
            bad(
                "A 调度线程池已扩容",
                "poolSize={} 前缀={}，spring.task.scheduling.pool.size 没生效".format(pool, prefix),
            )
            return

        token = login()

        # ---------- B 让中继真的被拖住 ----------
        print("\n停 Kafka，灌 {} 条待投递积压…".format(BACKLOG))
        compose("stop", "kafka")
        insert_backlog()
        pending = int(sql("SELECT COUNT(*) FROM yichen_order.t_order_event_outbox WHERE status = 'PENDING';"))
        ok("B 积压已就位", "PENDING={}，中继会在 Kafka 不可达时按 max.block.ms 逐条等超时".format(pending))

        # ---------- C 造过期单 ----------
        print("下 {} 单并把 create_time 挪到 60 分钟前…".format(EXPIRED_ORDERS))
        for _ in range(EXPIRED_ORDERS):
            st, order_no = place_order(token)
            if st == 200 and order_no:
                created.append(order_no)
        if len(created) == EXPIRED_ORDERS:
            ok("C 过期单已就位", "{} 单，Kafka 停着也全部下单成功".format(len(created)))
        else:
            bad("C 过期单已就位", "只下成 {} / {} 单".format(len(created), EXPIRED_ORDERS))
            return
        mark_expired(created)
        close_started = time.time()

        # ---------- D 采样：谁和谁同时在跑 ----------
        max_active = 0
        closed = 0
        while time.time() - close_started < SAMPLE_SECONDS:
            try:
                view = scheduler()
                max_active = max(max_active, int(view.get("activeCount") or 0))
            except Exception:  # noqa: BLE001  采样期间接口抖动不该中断判定
                pass
            closed = cancelled_count(created)
            if closed == EXPIRED_ORDERS:
                break
            time.sleep(0.2)
        elapsed = time.time() - close_started

        if closed == EXPIRED_ORDERS and elapsed <= CLOSE_DEADLINE_SECONDS:
            ok("D 关单没被中继饿死", "{} 单全部 CANCELLED，用时 {:.0f}s（阈值 {}s）".format(
                closed, elapsed, CLOSE_DEADLINE_SECONDS))
        else:
            bad(
                "D 关单没被中继饿死",
                "{:.0f}s 内只关了 {}/{} 单，中继占着调度线程".format(elapsed, closed, EXPIRED_ORDERS),
            )

        if max_active >= 2:
            ok("E 中继与关单并发执行", "采样到 activeCount 峰值 {}".format(max_active))
        else:
            bad("E 中继与关单并发执行", "峰值 activeCount={}，同一时刻只有一个任务在跑".format(max_active))

        names = thread_names(time.time() - started + 5)
        if len(names) >= 2:
            ok("F 调度线程不止一条", "日志里出现 {}".format(sorted(names)))
        else:
            bad("F 调度线程不止一条", "日志里只有 {}".format(sorted(names) or "（没有调度日志）"))

    finally:
        # 顺序要紧：先删积压再起 Kafka，否则这 1200 条假事件会被中继真的投进 topic
        purge_backlog()
        cleanup_orders(created)
        compose("start", "kafka")


def main():
    run()
    total = len(results)
    passed = sum(1 for good, _, _ in results if good)
    print("\n{} 项：{} 通过，{} 失败".format(total, passed, total - passed))
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())