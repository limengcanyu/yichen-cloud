#!/usr/bin/env python3
"""积压指标能抓、规则能加载：库存回补毒单 / 退款悬单从"清单接口"变成"可告警的数值"。

第六十五到七十轮把毒单做成了可查、可救、不假装。但可查的前提是有人去查——日志会被刷走，
清单接口不会主动叫醒任何人。这轮把两个积压数暴露成 Prometheus 指标，并配 `for: 5m/30m` 的规则。

脚本验证的是"这条链路真的通"，而不是"代码里写了 Gauge"：

    A 造 3 笔毒单（attempts=5，不会被自动重试捞走）
    B order 的 /actuator/prometheus 里 stuck 指标在刷新后变成 3
    C pending 指标同期为 0（毒单不算"还能自动重试"）
    D Prometheus 通过抓取拿到了同一个值（抓取链路没断）
    E Prometheus 已加载两条积压规则且 health=ok（规则文件写错会 health=err）
    F payment 的 refund_unsettled 指标存在，且与 Prometheus 里的值一致
    G 清理后指标回落（否则"指标只涨不落"本身就是误报源）
    I outbox 有一条发不出去的 PENDING 时，pending 指标真的涨（DEAD 规则看不见这种情况）
    J 它被投出去（SENT）后，pending 指标回落
    K 退款停在 REQUIRED/REFUNDING 时 inflight 涨 2、而 unsettled 一动不动（两个指标不重叠）
    L 清理后 inflight 回落，数据无残留

用法:
    python3 scripts/verify-backlog-metrics.py
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ORDER = os.environ.get("ORDER_URL", "http://127.0.0.1:8204")
PAYMENT = os.environ.get("PAYMENT_URL", "http://127.0.0.1:8205")
PROM = os.environ.get("PROM_URL", "http://127.0.0.1:9090")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()

ORDER_SCHEMA = "yichen_order"
PAYMENT_SCHEMA = "yichen_payment"
PREFIX = "OD-BM-"
BASE_ID = 9130000000000000000
MAX_ATTEMPTS = 5
STUCK_COUNT = 3

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def sql(statement):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", ORDER_SCHEMA, "-e", statement],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def sql_payment(statement):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", PAYMENT_SCHEMA, "-e", statement,
         ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def get(url, timeout=15):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.read().decode()
    except Exception as ex:  # noqa: BLE001
        print("    请求失败 {}: {}".format(url, ex))
        return None


def metric(base, name):
    """从 /actuator/prometheus 文本里取指标值（忽略标签，取第一行）"""
    body = get(base + "/actuator/prometheus")
    if not body:
        return None
    for line in body.splitlines():
        if line.startswith(name + "{") or line.startswith(name + " "):
            try:
                return float(line.rsplit(" ", 1)[1])
            except ValueError:
                return None
    return None


def prom_query(expr):
    body = get(PROM + "/api/v1/query?query=" + urllib.parse.quote(expr))
    if not body:
        return None
    try:
        data = json.loads(body)["data"]["result"]
    except Exception:  # noqa: BLE001
        return None
    if not data:
        return None
    try:
        return float(data[0]["value"][1])
    except Exception:  # noqa: BLE001
        return None


def wait_value(reader, predicate, seconds, label):
    deadline = time.time() + seconds
    last = None
    while time.time() < deadline:
        last = reader()
        if last is not None and predicate(last):
            return last
        time.sleep(5)
    print("    {} 超时，最后一次读到 {}".format(label, last))
    return last


def cleanup():
    sql("DELETE FROM t_order_item WHERE order_no LIKE '{}%';".format(PREFIX))
    sql("DELETE FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX))
    sql("DELETE FROM t_order_event_outbox WHERE event_id LIKE '{}%';".format(PREFIX))
    sql_payment("DELETE FROM t_refund WHERE refund_no LIKE '{}%';".format(PREFIX))


def seed():
    cleanup()
    for index in range(1, STUCK_COUNT + 1):
        sql(
            "INSERT INTO t_order (id, order_no, user_id, total_amount, status, payment_no,"
            " stock_released, release_attempts, create_time, update_time, deleted, version) VALUES"
            " ({0}, '{1}{2}', 2, 9.90, 'CANCELLED', NULL, 0, {3},"
            " NOW() - INTERVAL 30 MINUTE, NOW(), 0, 0);".format(
                BASE_ID + index, PREFIX, index, MAX_ATTEMPTS
            )
        )


def rules_loaded():
    body = get(PROM + "/api/v1/rules")
    if not body:
        return None
    try:
        groups = json.loads(body)["data"]["groups"]
    except Exception:  # noqa: BLE001
        return None
    found = {}
    for group in groups:
        for rule in group.get("rules", []):
            if rule.get("name") in (
                "YichenStockReleaseStuck",
                "YichenRefundUnsettled",
                "YichenOrderEventOutboxDead",
                "YichenOrderEventOutboxBacklog",
                "YichenRefundInflightStuck",
            ):
                found[rule["name"]] = rule.get("health")
    return found


def main():
    print("[A] 造 {} 笔毒单（attempts={}）".format(STUCK_COUNT, MAX_ATTEMPTS))
    seed()
    seeded = sql("SELECT COUNT(*) FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX))
    if seeded == str(STUCK_COUNT):
        ok("A 造数", "{} 笔毒单".format(STUCK_COUNT))
    else:
        bad("A 造数", "实际 {} 笔".format(seeded))
        return finish()

    print("\n[B] order 的 stuck 指标刷新成 {}".format(STUCK_COUNT))
    stuck = wait_value(
        lambda: metric(ORDER, "yichen_order_stock_release_stuck"),
        lambda v: v >= STUCK_COUNT,
        120,
        "stuck",
    )
    print("    stuck={}".format(stuck))
    if stuck is not None and stuck >= STUCK_COUNT:
        ok("B actuator 指标", "stuck={}".format(stuck))
    else:
        bad("B actuator 指标", "stuck={}".format(stuck))

    print("\n[C] pending 指标为 0：毒单不属于「还能自动重试」")
    pending = metric(ORDER, "yichen_order_stock_release_pending")
    print("    pending={}".format(pending))
    if pending == 0:
        ok("C pending 与 stuck 分开", "pending=0")
    else:
        bad("C pending 与 stuck 分开", "pending={}".format(pending))

    print("\n[D] Prometheus 抓到了同一个值（抓取链路通）")
    prom_stuck = wait_value(
        lambda: prom_query("yichen_order_stock_release_stuck"),
        lambda v: v >= STUCK_COUNT,
        60,
        "Prometheus stuck",
    )
    print("    Prometheus stuck={}".format(prom_stuck))
    if prom_stuck is not None and prom_stuck >= STUCK_COUNT:
        ok("D 抓取链路", "Prometheus 读到 {}".format(prom_stuck))
    else:
        bad("D 抓取链路", "Prometheus 读到 {}".format(prom_stuck))

    print("\n[E] 积压规则已加载且 health=ok（含本轮新增的两条）")
    rules = rules_loaded()
    print("    规则状态 {}".format(rules))
    wanted = (
        "YichenStockReleaseStuck",
        "YichenRefundUnsettled",
        "YichenOrderEventOutboxDead",
        "YichenOrderEventOutboxBacklog",
        "YichenRefundInflightStuck",
    )
    if rules and all(rules.get(name) == "ok" for name in wanted):
        ok("E 规则已加载", "{} 条 health=ok".format(len(wanted)))
    else:
        bad("E 规则已加载", "{}".format(rules))

    print("\n[F] payment 的悬单指标与 Prometheus 一致")
    local = metric(PAYMENT, "yichen_payment_refund_unsettled")
    remote = prom_query("yichen_payment_refund_unsettled")
    print("    payment={} Prometheus={}".format(local, remote))
    if local is not None and remote is not None and local == remote:
        ok("F 退款悬单指标", "两边都是 {}".format(int(local)))
    else:
        bad("F 退款悬单指标", "payment={} Prometheus={}".format(local, remote))

    print("\n[I] outbox 有一条发不出去的 PENDING：pending 指标真的涨")
    # next_retry_time 放到 30 天后：中继只捞 next_retry_time <= now 的行，所以它不会被投出去，
    # 会一直躺在 PENDING 里——这正是"中继停了"的形状（此时 DEAD 一个都不会涨）
    pending_base = metric(ORDER, "yichen_order_event_outbox_pending") or 0.0
    sql(
        "INSERT INTO t_order_event_outbox (id, event_id, topic, biz_key, payload, status, attempts,"
        " next_retry_time, create_time, update_time, deleted, version) VALUES"
        " ({}, '{}OB', 'yichen-order-events', '{}OB', '{{}}', 'PENDING', 0,"
        " NOW() + INTERVAL 30 DAY, NOW(), NOW(), 0, 0);".format(
            BASE_ID + 101, PREFIX, PREFIX
        )
    )
    pending = wait_value(
        lambda: metric(ORDER, "yichen_order_event_outbox_pending"),
        lambda v: v >= pending_base + 1,
        120,
        "outbox pending",
    )
    print("    pending {} -> {}".format(pending_base, pending))
    if pending is not None and pending >= pending_base + 1:
        ok("I outbox pending 指标", "{} -> {}".format(pending_base, pending))
    else:
        bad("I outbox pending 指标", "{} -> {}".format(pending_base, pending))

    print("\n[J] 这条事件被投出去（SENT）后，pending 回落")
    sql("UPDATE t_order_event_outbox SET status = 'SENT' WHERE event_id = '{}OB';".format(PREFIX))
    fallen_pending = wait_value(
        lambda: metric(ORDER, "yichen_order_event_outbox_pending"),
        lambda v: v <= pending_base,
        120,
        "outbox pending 回落",
    )
    print("    pending={}".format(fallen_pending))
    if fallen_pending is not None and fallen_pending <= pending_base:
        ok("J pending 能回落", "pending={}".format(fallen_pending))
    else:
        bad("J pending 能回落", "pending={}".format(fallen_pending))

    print("\n[K] 退款停在 REQUIRED/REFUNDING：inflight 涨 2，unsettled 不动")
    inflight_base = metric(PAYMENT, "yichen_payment_refund_inflight")
    settled_base = metric(PAYMENT, "yichen_payment_refund_unsettled")
    # attempts 直接置到上限之上：findRetryable 要求 attempts < maxAttempts，
    # 所以这两笔不会被重试任务捞走，状态稳定停在原处（真实世界里"重试任务停了"就是这样）
    for offset, status in ((1, "REQUIRED"), (2, "REFUNDING")):
        sql_payment(
            "INSERT INTO t_refund (id, refund_no, order_no, payment_no, amount, status, reason,"
            " attempts, create_time, update_time, deleted, version) VALUES"
            " ({0}, '{1}R{2}', '{1}R{2}', 'P-{1}R{2}', 0.01, '{3}', 'inflight 探针', 99,"
            " NOW(), NOW(), 0, 0);".format(BASE_ID + 200 + offset, PREFIX, offset, status)
        )
    inflight = wait_value(
        lambda: metric(PAYMENT, "yichen_payment_refund_inflight"),
        lambda v: inflight_base is not None and v >= inflight_base + 2,
        120,
        "refund inflight",
    )
    settled_now = metric(PAYMENT, "yichen_payment_refund_unsettled")
    print("    inflight {} -> {}，unsettled {} -> {}".format(inflight_base, inflight, settled_base, settled_now))
    if inflight is not None and inflight_base is not None and inflight >= inflight_base + 2:
        if settled_now == settled_base:
            ok("K 两个退款指标不重叠", "inflight {} -> {}，unsettled 保持 {}".format(inflight_base, inflight, settled_now))
        else:
            bad("K 两个退款指标不重叠", "inflight 涨了，但 unsettled 也变了：{} -> {}".format(settled_base, settled_now))
    else:
        bad("K 两个退款指标不重叠", "inflight {} -> {}".format(inflight_base, inflight))

    print("\n[L] 清理后 inflight 回落")
    sql_payment("DELETE FROM t_refund WHERE refund_no LIKE '{}%';".format(PREFIX))
    inflight_back = wait_value(
        lambda: metric(PAYMENT, "yichen_payment_refund_inflight"),
        lambda v: inflight_base is not None and v <= inflight_base,
        120,
        "inflight 回落",
    )
    print("    inflight={}".format(inflight_back))
    if inflight_back is not None and inflight_base is not None and inflight_back <= inflight_base:
        ok("L inflight 能回落", "inflight={}".format(inflight_back))
    else:
        bad("L inflight 能回落", "inflight={}".format(inflight_back))

    print("\n[G] 清理后指标回落（只会涨的指标等于天天误报）")
    cleanup()
    fallen = wait_value(
        lambda: metric(ORDER, "yichen_order_stock_release_stuck"),
        lambda v: v < STUCK_COUNT,
        120,
        "stuck 回落",
    )
    print("    stuck={}".format(fallen))
    if fallen is not None and fallen < STUCK_COUNT:
        ok("G 指标能回落", "stuck={}".format(fallen))
    else:
        bad("G 指标能回落", "stuck={}".format(fallen))

    return finish()


def finish():
    try:
        cleanup()
    except Exception as exc:  # noqa: BLE001
        print("清理失败（不影响结论）: {}".format(exc))
    left = sql("SELECT COUNT(*) FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX))
    left_outbox = sql("SELECT COUNT(*) FROM t_order_event_outbox WHERE event_id LIKE '{}%';".format(PREFIX))
    left_refund = sql_payment("SELECT COUNT(*) FROM t_refund WHERE refund_no LIKE '{}%';".format(PREFIX))
    if left == "0" and left_outbox == "0" and left_refund == "0":
        ok("H 测试数据已清理", "订单 / outbox / 退款都无残留")
    else:
        bad(
            "H 测试数据已清理",
            "订单 {} / outbox {} / 退款 {}".format(left, left_outbox, left_refund),
        )

    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())