#!/usr/bin/env python3
"""退款重试的"饿死"问题：选单按 id 升序时，队头那批会永远占住位置。

原来的 findRetryable:

    where status in (REQUIRED, REFUNDING)
      and attempts < 3
    order by id asc limit 50

id 永不变，所以队头那 50 笔一旦长期失败（渠道持续拒绝，或者每轮预算只够做前几笔），
后面新进来的单永远轮不到——第五十轮的支付查单、第四十九轮的库存对账都是同一个病。

改成 order by update_time asc 之后，失败一次（update_time 刷新）就自动排到队尾，
队头每轮都在换人。再配一个 min-gap-seconds，把"刚动过"的单排除掉，
避免同一笔在相邻两轮里被反复选中、等于没轮到别人。

脚本验两件独立的事：

    A 就绪：重试接口能调
    B 造 60 笔可选单，id 越小 update_time 越新（id 顺序与 update_time 顺序相反）
    C 跑一轮：被处理的是"update_time 最老的 50 笔"（id 10~59），不是 id 最小的 50 笔
    D id 0~9 那 10 笔（update_time 最新）原封不动 —— 旧逻辑下它们才是队头
    E 再造 3 笔刚更新的单：跑一轮应当一笔都不捞（min-gap 生效）
    F 把 3 笔的 update_time 挪到 2 小时前：再跑一轮，3 笔都被处理
    G 清理测试数据

用法:
    python3 scripts/verify-refund-retry-fairness.py
"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

# 直接打 payment 服务：/internal/** 在网关后面还要过 JWT 过滤器，绕开它才只验这一件事
PAYMENT = os.environ.get("PAYMENT_BASE", "http://127.0.0.1:8205")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()
INTERNAL_KEY = {"X-Internal-Key": "yichen-internal-dev-key"}

# 与 RefundRetryRunner.BATCH_SIZE 对齐：脚本断言的就是"一轮取 50 笔"
BATCH = 50
BASE_ID = 900_000_000_000_000_000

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


def http(method, url, body=None, headers=None):
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read() or b"{}"
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"message": raw.decode(errors="replace")[:200]}


def run_retry_round():
    """触发一轮重试，返回 (scanned, done, skipped)。"""
    status, body = http("POST", PAYMENT + "/internal/refunds/retry/run", headers=INTERNAL_KEY)
    if status != 200 or not body.get("data"):
        raise RuntimeError("触发重试失败 status={} body={}".format(status, body))
    data = body["data"]
    return data.get("scanned"), data.get("done"), data.get("skipped")


def count_by_status():
    rows = sql(
        "yichen_payment",
        "select status, count(*) from t_refund where refund_no like 'RF-FAIR-%' group by status order by status;",
    )
    out = {}
    for line in rows.splitlines():
        parts = line.split("\t")
        if len(parts) == 2:
            out[parts[0]] = int(parts[1])
    return out


def status_of(prefix):
    rows = sql(
        "yichen_payment",
        "select refund_no, status from t_refund where refund_no like '{}%' order by refund_no;".format(prefix),
    )
    out = {}
    for line in rows.splitlines():
        parts = line.split("\t")
        if len(parts) == 2:
            out[parts[0]] = parts[1]
    return out


def cleanup():
    sql("yichen_payment", "delete from t_refund where refund_no like 'RF-FAIR-%';")


def build_values(rows):
    """rows: (refund_no, id, minutes_ago)"""
    # 一张订单最多一笔退款（uk_order_no），所以 order_no 也得跟着编号走
    return ",".join(
        "({}, '{}', 'OD{}', 'PAY{}', 1.00, 'REFUNDING', 0, NOW() - INTERVAL {} MINUTE, NOW() - INTERVAL {} MINUTE, 0, 0)".format(
            rid, rno, rno[2:], rno[2:], minutes, minutes
        )
        for rno, rid, minutes in rows
    )


def insert_refunds(rows):
    sql(
        "yichen_payment",
        "insert into t_refund (id, refund_no, order_no, payment_no, amount, status, attempts,"
        " create_time, update_time, deleted, version) values " + build_values(rows) + ";",
    )


def main():
    cleanup()

    # A 就绪
    status, body = http("POST", PAYMENT + "/internal/refunds/retry/run", headers=INTERNAL_KEY)
    if status != 200:
        bad("A 重试接口就绪", "status={} body={}".format(status, body))
        return finish()
    ok("A 重试接口就绪", "scanned={} done={}".format(body["data"].get("scanned"), body["data"].get("done")))

    # B 60 笔可选单，故意让 id 与 update_time 反着排：
    #    i=0  → id 最小、update_time 141 分钟前（较新）
    #    i=59 → id 最大、update_time 200 分钟前（最老）
    # 这样两种排序会选出完全不同的 50 笔，脚本才分得清旧逻辑和新逻辑。
    # 全部远超过 min-gap，天然都可选。
    rows = [("RF-FAIR-ORD-{:02d}".format(i), BASE_ID + i, 141 + i) for i in range(60)]
    insert_refunds(rows)
    total = count_by_status().get("REFUNDING", 0)
    if total == 60:
        ok("B 造了 60 笔可选退款单", "i=0 是 141 分钟前、i=59 是 200 分钟前：id 越大越老")
    else:
        bad("B 造了 60 笔可选退款单", "库里 REFUNDING={}（期望 60）".format(total))
        cleanup()
        return finish()

    # C 跑一轮：应当处理 update_time 最老的 50 笔 = i 10~59（id 最大的那批）
    scanned, done, skipped = run_retry_round()
    oldest = status_of("RF-FAIR-ORD-")
    refunded = [k for k, v in oldest.items() if v == "REFUNDED"]
    expected = {"RF-FAIR-ORD-{:02d}".format(i) for i in range(10, 60)}
    if scanned == BATCH and set(refunded) == expected:
        ok("C 一轮处理的是 update_time 最老的 50 笔", "scanned={} done={} 处理了 ORD-10~59".format(scanned, done))
    else:
        got = sorted(refunded)[:3]
        bad(
            "C 一轮处理的是 update_time 最老的 50 笔",
            "scanned={} 已退款 {} 笔，其中={}（期望恰好是 ORD-10~59）".format(scanned, len(refunded), got),
        )

    # D id 最小的 10 笔（update_time 最新）不能被碰 —— 旧逻辑下正是它们占着队头
    untouched = [k for k, v in oldest.items() if v == "REFUNDING"]
    expect_untouched = {"RF-FAIR-ORD-{:02d}".format(i) for i in range(0, 10)}
    if set(untouched) == expect_untouched:
        ok("D update_time 最新的 10 笔原封不动", "旧逻辑按 id 升序，会先做这 10 笔，最老的 50 笔永远轮不到")
    else:
        bad("D update_time 最新的 10 笔原封不动", "仍待处理={}（期望 ORD-00~09）".format(sorted(untouched)[:5]))

    # E 先把上一段剩下的 10 笔清掉，库里只留"刚造的单"，才能断言 scanned=0
    sql(
        "yichen_payment",
        "delete from t_refund where refund_no like 'RF-FAIR-ORD-%' and status = 'REFUNDING';",
    )
    fresh = [("RF-FAIR-NEW-{:02d}".format(i), BASE_ID + 500 + i, 0) for i in range(3)]
    insert_refunds(fresh)
    scanned, done, skipped = run_retry_round()
    if scanned == 0:
        ok("E 刚更新过的单被 min-gap 拦住", "scanned=0（间隔 30 秒内不再选同一批）")
    else:
        bad("E 刚更新过的单被 min-gap 拦住", "scanned={} done={}（刚造的单立刻又被选中了）".format(scanned, done))

    # F 把它们的 update_time 挪到 2 小时前，就能被选中
    sql(
        "yichen_payment",
        "update t_refund set update_time = NOW() - INTERVAL 2 HOUR where refund_no like 'RF-FAIR-NEW-%';",
    )
    scanned, done, skipped = run_retry_round()
    fresh_status = status_of("RF-FAIR-NEW-")
    all_done = all(v == "REFUNDED" for v in fresh_status.values()) and len(fresh_status) == 3
    if scanned == 3 and done == 3 and all_done:
        ok("F update_time 挪旧后立刻被处理", "scanned=3 done=3 三笔都 REFUNDED")
    else:
        bad("F update_time 挪旧后立刻被处理", "scanned={} done={} 状态={}".format(scanned, done, fresh_status))

    # G 清理
    cleanup()
    left = sql("yichen_payment", "select count(*) from t_refund where refund_no like 'RF-FAIR-%';")
    if left == "0":
        ok("G 测试数据已清理", "t_refund 无残留")
    else:
        bad("G 测试数据已清理", "还剩 {} 条".format(left))

    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())