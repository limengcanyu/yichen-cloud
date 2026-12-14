#!/usr/bin/env python3
"""outbox 已投递事件的保留期清理：过期的 SENT 真被删掉，没发出去的一条都不能动。

背景（第七十六轮留下的尾巴）：事件改成"同事务写表 + 中继补投"之后，每下一单就多一行。
SENT 的行只在排查、重放时有用，留着不删就是一张只涨不跌的表——备份、迁移、DDL 都会越来越慢。

这个脚本钉三件事：

    A 过期的 SENT 被物理删掉（不是打 deleted 标记——打标记表照样长）
    B 边界内的 SENT（6 天前，保留期 7 天）必须留着
    C PENDING / DEAD 一条都不能少：前者还没发出去，后者等人工重开，删掉就是真丢事件

外加两条口径：接口返回值要等于实际删掉的行数、指标 cleaned_total 要跟着涨；
最后看一眼清理之后 /events/summary 的 sent 数和库里 COUNT 是否还对得上。

用法：
    python3 scripts/verify-outbox-retention.py
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

ORDER = os.environ.get("ORDER_URL", "http://127.0.0.1:8204")
PROM = os.environ.get("PROM", "http://127.0.0.1:9090")
INTERNAL_KEY = os.environ.get("INTERNAL_KEY", "yichen-internal-dev-key")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()

TOPIC = "yichen-order-created"
APP = "yichen-order-service"
ID_BASE = 9205000000000000000
PREFIX = "RT-{}".format(int(time.time()))

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


def http(method, url, body=None, timeout=30, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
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


def internal(method, path):
    return http(method, ORDER + path, None, 60, {"X-Internal-Key": INTERNAL_KEY})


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


def prom(query):
    """查不到当 0：Counter 没被创建过时 Prometheus 给空结果，等价于"还没涨过"。"""
    st, body = http(
        "GET", "{}/api/v1/query?{}".format(PROM, urllib.parse.urlencode({"query": query})), None, 30
    )
    if st != 200:
        return 0.0
    result = (body.get("data") or {}).get("result") or []
    if not result:
        return 0.0
    return float(result[0]["value"][1])


def cleaned_metric():
    """标签是 application 不是 app——查询串里写错标签不会报错，只会安静地返回 0。"""
    return prom('yichen_order_event_outbox_cleaned_total{{application="{}"}}'.format(APP))


def wait_metric_at_least(target, timeout=40, interval=2.0):
    """Prometheus 是拉模型，清理完要等一次抓取才看得到，直接查会读到旧样本。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = cleaned_metric()
        if value >= target:
            return value
        time.sleep(interval)
    return cleaned_metric()


# biz_key -> 预期结果；同一个 key 后面用它查库
ROWS = {}


def seed(tag, status, age_days, next_retry_days=0):
    """直接插一行，绕开下单——这里测的是清理，不需要真单真库存。"""
    biz_key = "{}-{}".format(PREFIX, tag)
    event_id = "evt-" + uuid.uuid4().hex
    row_id = ID_BASE + len(ROWS) + 1
    sql(
        "INSERT INTO yichen_order.t_order_event_outbox"
        " (id, event_id, topic, biz_key, payload, status, attempts, next_retry_time,"
        "  create_time, update_time, deleted, version)"
        " VALUES ({}, '{}', '{}', '{}', '{{\"probe\":\"{}\"}}', '{}', 0,"
        "  NOW() {} INTERVAL {} DAY, NOW() {} INTERVAL {} DAY, NOW() {} INTERVAL {} DAY, 0, 0);".format(
            row_id,
            event_id,
            TOPIC,
            biz_key,
            tag,
            status,
            "-" if next_retry_days < 0 else "+",
            abs(next_retry_days),
            "-" if age_days else "+",
            abs(age_days) if age_days else 0,
            "-" if age_days else "+",
            abs(age_days) if age_days else 0,
        )
    )
    ROWS[biz_key] = (status, row_id)
    return biz_key


def alive(biz_keys):
    """这些 biz_key 里还在库里的那些（物理删掉的就不在结果里）。"""
    if not biz_keys:
        return set()
    quoted = ",".join("'{}'".format(k) for k in biz_keys)
    out = sql(
        "SELECT biz_key FROM yichen_order.t_order_event_outbox WHERE biz_key IN ({});".format(quoted)
    )
    return {line.strip() for line in out.splitlines() if line.strip()}


def status_of(biz_key):
    out = sql(
        "SELECT status, attempts FROM yichen_order.t_order_event_outbox WHERE biz_key = '{}';".format(biz_key)
    )
    if not out:
        return None
    parts = out.splitlines()[0].split("\t")
    return parts[0], int(parts[1])


def summary():
    st, body = internal("GET", "/internal/orders/events/summary")
    if st != 200:
        raise RuntimeError("summary 接口 status={}".format(st))
    return body.get("data") or {}


def cleanup(batches=5):
    st, body = internal("POST", "/internal/orders/events/cleanup?batches={}".format(batches))
    if st != 200:
        raise RuntimeError("cleanup 接口 status={} body={}".format(st, body))
    return int(body.get("data") or 0)


def purge(biz_keys):
    if not biz_keys:
        return
    quoted = ",".join("'{}'".format(k) for k in biz_keys)
    sql("DELETE FROM yichen_order.t_order_event_outbox WHERE biz_key IN ({});".format(quoted))


def run():
    old_sent = [seed("old-sent-{}".format(i), "SENT", 8) for i in range(1, 4)]
    edge_sent = seed("edge-sent", "SENT", 6)
    fresh_sent = seed("fresh-sent", "SENT", 0)
    # PENDING 的 next_retry 推到一年后：不然中继会把这条真投出去，改成 SENT 后本用例就失去意义
    old_pending = seed("old-pending", "PENDING", 8, next_retry_days=365)
    old_dead = seed("old-dead", "DEAD", 8, next_retry_days=-8)

    seeded = alive(list(ROWS))
    if len(seeded) == len(ROWS):
        ok("A 造数就位", "{} 行：3 条 8 天前 SENT / 1 条 6 天前 SENT / 1 条新 SENT / 1 条 8 天前 PENDING / 1 条 8 天前 DEAD".format(len(seeded)))
    else:
        bad("A 造数就位", "应 {} 行，实际 {} 行".format(len(ROWS), len(seeded)))
        return

    before = cleaned_metric()
    deleted = cleanup(5)

    gone = [k for k in old_sent if k not in alive(old_sent)]
    if len(gone) == len(old_sent):
        ok("B 过期 SENT 被物理删掉", "3 条 8 天前的行已不在表里（不是打 deleted 标记），接口返回 removed={}".format(deleted))
    else:
        bad("B 过期 SENT 被物理删掉", "还剩 {} 条：{}".format(len(old_sent) - len(gone), alive(old_sent)))

    left = alive([edge_sent, fresh_sent, old_pending, old_dead])
    expected = {edge_sent, fresh_sent, old_pending, old_dead}
    if left == expected:
        ok("C 保留期内/未发出的都留着", "6 天前 SENT、新 SENT、PENDING、DEAD 各 1 条都在")
    else:
        bad("C 保留期内/未发出的都留着", "应留 {}，实际 {}".format(sorted(expected), sorted(left)))

    state = status_of(old_pending)
    if state and state[0] == "PENDING" and state[1] == 0:
        ok("D PENDING 状态没被动过", "仍是 PENDING，attempts=0")
    else:
        bad("D PENDING 状态没被动过", "期望 ('PENDING', 0)，实际 {}".format(state))

    if deleted >= 3:
        ok("E 返回条数对得上", "cleanup 返回 {}，本次至少删掉 3 条自己的过期行".format(deleted))
    else:
        bad("E 返回条数对得上", "cleanup 返回 {}，少于本次造的 3 条".format(deleted))

    after = wait_metric_at_least(before + 3)
    if after - before >= 3:
        ok("F cleaned_total 在涨", "{} → {}".format(before, after))
    else:
        bad("F cleaned_total 在涨", "清理前后 {} → {}，至少应涨 3".format(before, after))

    again = cleanup(5)
    still = alive([edge_sent, fresh_sent, old_pending, old_dead])
    if still == expected and again == 0:
        ok("G 再跑一轮是空的", "第二次返回 0，留下的 4 行还在")
    else:
        bad("G 再跑一轮是空的", "第二次返回 {}，留下的实际 {}".format(again, sorted(still)))

    st, body = internal("GET", "/internal/orders/events/summary")
    db_sent = int(sql("SELECT COUNT(*) FROM yichen_order.t_order_event_outbox WHERE status = 'SENT';"))
    api_sent = (body.get("data") or {}).get("sent") if st == 200 else None
    if api_sent == db_sent:
        ok("H 清理后统计口径一致", "summary sent={} = 库 COUNT(SENT)={}".format(api_sent, db_sent))
    else:
        bad("H 清理后统计口径一致", "summary sent={}，库里 {}（status={}）".format(api_sent, db_sent, st))

    # 这 4 行是本脚本的探针，留在库里会污染后面的用例
    purge([edge_sent, fresh_sent, old_pending, old_dead])


def main():
    try:
        run()
    finally:
        purge(list(ROWS))
    total = len(results)
    passed = sum(1 for good, _, _ in results if good)
    print("\n{} 项：{} 通过，{} 失败".format(total, passed, total - passed))
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())