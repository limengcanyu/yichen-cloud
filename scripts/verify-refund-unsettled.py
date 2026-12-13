#!/usr/bin/env python3
"""悬着的退款单：必须能列出清单，不能只有一个数字。

退款有两类"自己不会消失"的状态：

- `UNKNOWN`：调渠道超时，不知道钱退没退。代码里有 `unknown/count`，但只给数字——
  运维知道"有 2 笔"，不知道是哪 2 笔，只能放弃；
- `FAILED`：失败次数到 3 转人工。`findRetryable` 只捞 `REQUIRED/REFUNDING`，
  所以 FAILED 从这一刻起不进任何统计、不出现任何地方。

这轮补的是清单：

    GET /internal/refunds/unsettled?limit=50    UNKNOWN + FAILED，按 update_time 升序

并且每轮重试结束都把悬单数报出来（`RefundRetryRunner.Summary.stuck` + 一条 warn）。

造数直接写 `t_refund`（3 笔：UNKNOWN / FAILED / REFUNDED），前缀 `RF-UN-`。
不造可重试的 REQUIRED/REFUNDING——那样 retry/run 会真去调渠道、还要造支付单，
和"悬单能不能被看到"没关系。正因为没有可重试单，D 项正好验证"本轮 0 笔也要报 stuck"。

用法:
    python3 scripts/verify-refund-unsettled.py
"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

PAYMENT = os.environ.get("PAYMENT_URL", "http://127.0.0.1:8205")
INTERNAL_KEY = os.environ.get("INTERNAL_KEY", "yichen-internal-dev-key")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()

PAYMENT_SCHEMA = "yichen_payment"
PREFIX = "RF-UN-"
BASE_ID = 9080000000000000000

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def sql(statement, schema=PAYMENT_SCHEMA):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", schema, "-e", statement],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def internal(method, path):
    req = urllib.request.Request(PAYMENT + path, method=method)
    req.add_header("X-Internal-Key", INTERNAL_KEY)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as ex:
        try:
            return ex.code, json.loads(ex.read().decode())
        except Exception:  # noqa: BLE001
            return ex.code, {}


def unsettled(limit=50):
    st, body = internal("GET", "/internal/refunds/unsettled?limit={}".format(limit))
    if st != 200:
        raise RuntimeError("unsettled 接口 status={} body={}".format(st, body))
    return body.get("data") or []


def cleanup():
    sql("DELETE FROM t_refund WHERE refund_no LIKE '{}%';".format(PREFIX))


def seed():
    cleanup()
    sql(
        "INSERT INTO t_refund (id, refund_no, order_no, payment_no, amount, status, reason,"
        " attempts, fail_reason, refund_time, executing_until, create_time, update_time, deleted, version) VALUES"
        " ({0}, 'RF-UN-1', 'OD-UN-1', 'PAY-UN-1', 9.90, 'UNKNOWN', '关单后支付', 1,"
        "  'Read timed out', NULL, NULL, NOW() - INTERVAL 40 MINUTE, NOW() - INTERVAL 30 MINUTE, 0, 0),"
        " ({1}, 'RF-UN-2', 'OD-UN-2', 'PAY-UN-2', 9.90, 'FAILED', '关单后支付', 3,"
        "  'channel rejected', NULL, NULL, NOW() - INTERVAL 20 MINUTE, NOW() - INTERVAL 10 MINUTE, 0, 0),"
        " ({2}, 'RF-UN-3', 'OD-UN-3', 'PAY-UN-3', 9.90, 'REFUNDED', '关单后支付', 1,"
        "  NULL, NOW() - INTERVAL 5 MINUTE, NULL, NOW() - INTERVAL 6 MINUTE, NOW() - INTERVAL 5 MINUTE, 0, 0);".format(
            BASE_ID + 1, BASE_ID + 2, BASE_ID + 3
        )
    )


def main():
    print("[A] 造数：UNKNOWN 一笔（failReason=超时）、FAILED 一笔（attempts=3）、REFUNDED 一笔")
    seed()
    total = sql("SELECT COUNT(*) FROM t_refund WHERE refund_no LIKE '{}%';".format(PREFIX))
    if total == "3":
        ok("A 造数", "3 笔")
    else:
        bad("A 造数", "只造出 {} 笔".format(total))
        return finish()

    print("\n[B] 清单必须含 UNKNOWN + FAILED，已退款的不能混进来")
    items = [i for i in unsettled() if str(i.get("refundNo", "")).startswith(PREFIX)]
    got = sorted((i.get("refundNo"), i.get("status")) for i in items)
    expect = [("RF-UN-1", "UNKNOWN"), ("RF-UN-2", "FAILED")]
    if got == expect:
        ok("B 清单命中悬单", "{}".format(got))
    else:
        bad("B 清单命中悬单", "期望 {}，实际 {}".format(expect, got))

    print("\n[C] 清单要带 failReason：只有单号还是得回库翻为什么失败")
    reasons = {i.get("refundNo"): i.get("failReason") for i in items}
    if reasons.get("RF-UN-1") == "Read timed out" and reasons.get("RF-UN-2") == "channel rejected":
        ok("C 带失败原因", "UNKNOWN / FAILED 都有 failReason")
    else:
        bad("C 带失败原因", "实际 {}".format(reasons))

    print("\n[D] 没有可重试单时，手动重试也要报悬单数")
    st, body = internal("POST", "/internal/refunds/retry/run")
    retry = body.get("data") or {}
    print("    retry/run 返回 status={} {}".format(st, retry))
    if st == 200 and retry.get("scanned", 0) == 0 and retry.get("stuck", 0) >= 2:
        ok("D 空批次也报 stuck", "scanned=0 stuck={}".format(retry.get("stuck")))
    else:
        bad("D 空批次也报 stuck", "status={} 返回={}".format(st, retry))

    print("\n[E] 人工把 UNKNOWN 落成 REFUNDED 后，它从清单里消失")
    st, body = internal("GET", "/internal/refunds/unknown/count")
    unknown_before = body.get("data") if st == 200 else None
    stuck_before = retry.get("stuck")
    note = urllib.parse.quote("渠道后台确认已退")
    st, body = internal("POST", "/internal/refunds/RF-UN-1/resolve?status=REFUNDED&note=" + note)
    if st != 200:
        bad("E 人工收尾可用", "resolve status={} body={}".format(st, body))
    else:
        left = sorted(i.get("refundNo") for i in unsettled() if str(i.get("refundNo", "")).startswith(PREFIX))
        if left == ["RF-UN-2"]:
            ok("E 人工收尾可用", "清单只剩 FAILED 那笔")
        else:
            bad("E 人工收尾可用", "清单还剩 {}".format(left))

    print("\n[F] FAILED 不在 unknown/count 里——旧接口看不到它，新清单才看得到")
    st, body = internal("GET", "/internal/refunds/unknown/count")
    unknown_after = body.get("data") if st == 200 else None
    st2, body2 = internal("POST", "/internal/refunds/retry/run")
    stuck_after = (body2.get("data") or {}).get("stuck")
    print("    unknown/count 前={} 后={}，stuck 前={} 后={}".format(
        unknown_before, unknown_after, stuck_before, stuck_after))
    # 本地/CI 库里可能还有历史悬单，所以只断相对变化：这笔 UNKNOWN 收尾后两个数都该减 1，
    # 并且 stuck 一定比 unknown 大（多出来的就是旧接口看不见的 FAILED）
    if (
        unknown_before is not None
        and unknown_after == unknown_before - 1
        and stuck_before is not None
        and stuck_after == stuck_before - 1
        and stuck_after > unknown_after
    ):
        ok("F FAILED 被单独看见", "逐笔收尾后两个计数各减 1，stuck 仍比 unknown 多")
    else:
        bad("F FAILED 被单独看见", "unknown {}→{} stuck {}→{}".format(
            unknown_before, unknown_after, stuck_before, stuck_after))

    return finish()


def finish():
    try:
        cleanup()
    except Exception as exc:  # noqa: BLE001
        print("清理失败（不影响结论）: {}".format(exc))
    left = sql("SELECT COUNT(*) FROM t_refund WHERE refund_no LIKE '{}%';".format(PREFIX))
    if left == "0":
        ok("G 测试数据已清理", "t_refund 无残留")
    else:
        bad("G 测试数据已清理", "还剩 {} 笔".format(left))

    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())