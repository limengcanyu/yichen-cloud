#!/usr/bin/env python3
"""退款 FAILED 单的活路：重开 → 自动重试 → 退成功。

上一轮证明了悬单`FAILED`能列出来，但当时只能看：`execute`（`mock-refund` 走的也是它）碰到
FAILED 直接抛"已转人工"，`findRetryable` 只捞 REQUIRED/REFUNDING。也就是说这张单在系统里
是死的，人工确认渠道可以退之后，唯一办法是手改数据库。

这轮补的入口：

    POST /internal/refunds/{refundNo}/reopen    FAILED → REQUIRED、attempts 归零

脚本走完整闭环：造一笔 FAILED → 确认它是死的 → 重开 → 再执行 → 退成功 → 从悬单清单消失。
顺带验证"已退款的不许重开"（否则就是重复退款）。

用法:
    python3 scripts/verify-refund-reopen.py
"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

PAYMENT = os.environ.get("PAYMENT_URL", "http://127.0.0.1:8205")
INTERNAL_KEY = os.environ.get("INTERNAL_KEY", "yichen-internal-dev-key")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()

PAYMENT_SCHEMA = "yichen_payment"
PREFIX = "RF-RO-"
BASE_ID = 9090000000000000000
REFUND_NO = PREFIX + "1"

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


def row():
    out = sql(
        "SELECT status, attempts, IFNULL(fail_reason,'') FROM t_refund WHERE refund_no = '{}';".format(REFUND_NO)
    )
    if not out:
        return None
    parts = out.split("\t")
    return {"status": parts[0], "attempts": int(parts[1]), "failReason": parts[2] if len(parts) > 2 else ""}


def in_unsettled():
    st, body = internal("GET", "/internal/refunds/unsettled?limit=200")
    if st != 200:
        raise RuntimeError("unsettled 接口 status={}".format(st))
    return REFUND_NO in [i.get("refundNo") for i in (body.get("data") or [])]


def cleanup():
    sql("DELETE FROM t_refund WHERE refund_no LIKE '{}%';".format(PREFIX))


def seed():
    cleanup()
    sql(
        "INSERT INTO t_refund (id, refund_no, order_no, payment_no, amount, status, reason,"
        " attempts, fail_reason, refund_time, executing_until, create_time, update_time, deleted, version) VALUES"
        " ({0}, '{1}', 'OD-RO-1', 'PAY-RO-1', 9.90, 'FAILED', '关单后支付', 3,"
        "  'channel rejected', NULL, NULL, NOW() - INTERVAL 30 MINUTE, NOW() - INTERVAL 10 MINUTE, 0, 0);".format(
            BASE_ID + 1, REFUND_NO
        )
    )


def err_text(body):
    return str(body.get("message") or body.get("msg") or "")


def main():
    print("[A] 造一笔 FAILED（attempts=3，失败原因 channel rejected）")
    seed()
    current = row()
    if current and current["status"] == "FAILED" and current["attempts"] == 3:
        ok("A 造数", "FAILED / attempts=3")
    else:
        bad("A 造数", "实际 {}".format(current))
        return finish()

    print("\n[B] 它出现在悬单清单里")
    if in_unsettled():
        ok("B 出现在清单", REFUND_NO)
    else:
        bad("B 出现在清单", "清单里没有 {}".format(REFUND_NO))

    print("\n[C] 先证明它是死单：直接执行退款必须被拒")
    st, body = internal("POST", "/internal/refunds/{}/mock-refund".format(REFUND_NO))
    print("    mock-refund status={} message={}".format(st, err_text(body)))
    if st != 200 and "转人工" in err_text(body):
        ok("C FAILED 是死单", "拒绝执行：{}".format(err_text(body)))
    else:
        bad("C FAILED 是死单", "居然执行了？status={} body={}".format(st, body))

    print("\n[D] 重开：状态回 REQUIRED、attempts 归零、失败原因清掉")
    st, body = internal("POST", "/internal/refunds/{}/reopen".format(REFUND_NO))
    data = body.get("data") or {}
    current = row()
    print("    reopen status={} 返回={}".format(st, data))
    if (
        st == 200
        and data.get("status") == "REQUIRED"
        and current
        and current["status"] == "REQUIRED"
        and current["attempts"] == 0
        and current["failReason"] == ""
    ):
        ok("D 重开成功", "REQUIRED / attempts=0 / failReason 已清空")
    else:
        bad("D 重开成功", "接口={} 库里={}".format(data, current))

    print("\n[E] 再执行一次：渠道正常，应该退成功")
    st, body = internal("POST", "/internal/refunds/{}/mock-refund".format(REFUND_NO))
    data = body.get("data") or {}
    if st == 200 and data.get("status") == "REFUNDED":
        ok("E 重开后能退成功", "status=REFUNDED")
    else:
        bad("E 重开后能退成功", "status={} 返回={}".format(st, data))

    print("\n[F] 退成功之后从悬单清单消失")
    if not in_unsettled():
        ok("F 清单里已消失", "REFUNDED 不再算悬单")
    else:
        bad("F 清单里已消失", "{} 还在清单里".format(REFUND_NO))

    print("\n[G] 已退款的单不许重开（否则就是重复退款）")
    st, body = internal("POST", "/internal/refunds/{}/reopen".format(REFUND_NO))
    current = row()
    print("    reopen(REFUNDED) status={} message={}".format(st, err_text(body)))
    if st != 200 and current and current["status"] == "REFUNDED":
        ok("G 已退款拒绝重开", "状态仍是 REFUNDED")
    else:
        bad("G 已退款拒绝重开", "status={} 库里={}".format(st, current))

    return finish()


def finish():
    try:
        cleanup()
    except Exception as exc:  # noqa: BLE001
        print("清理失败（不影响结论）: {}".format(exc))
    left = sql("SELECT COUNT(*) FROM t_refund WHERE refund_no LIKE '{}%';".format(PREFIX))
    if left == "0":
        ok("H 测试数据已清理", "t_refund 无残留")
    else:
        bad("H 测试数据已清理", "还剩 {} 笔".format(left))

    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())