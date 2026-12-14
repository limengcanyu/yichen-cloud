#!/usr/bin/env python3
"""明细缺失不能算"已回补"：无从下手 ≠ 处理完成。

原来 `OrderStockReleaseService.release` 碰到订单明细为空，只打一条 error 就把 `stock_released`
置 1，理由是"无从下手，标记已处理避免无限重试"。后果是这笔单从此既不在待回补清单里、也不会
被任何人看到——库存少还了，系统却认为账已结清。

改成记失败次数（`release_attempts + 1`），让它按正常重试节奏累积到阈值、进毒单清单。
脚本验证这条链路：

    A 造单：CANCELLED / stock_released=0 / attempts=0，故意不造明细
    B 跑一轮回补：失败 1 笔、订单没被标记、attempts=1
    C 再跑 4 轮：attempts 到 5，仍在待回补状态
    D 它出现在毒单清单里（人工能看到"这单自动救不了"）
    E 重开后再跑一轮：仍然失败、attempts 回到 1——重开不能把"缺明细"变成"已回补"
    F 清理

用法:
    python3 scripts/verify-stock-release-missing-items.py
"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

ORDER = os.environ.get("ORDER_URL", "http://127.0.0.1:8204")
INTERNAL_KEY = os.environ.get("INTERNAL_KEY", "yichen-internal-dev-key")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()

ORDER_SCHEMA = "yichen_order"
PREFIX = "OD-MI-"
BASE_ID = 9120000000000000000
MAX_ATTEMPTS = 5
ORDER_NO = PREFIX + "1"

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


def internal(method, path):
    req = urllib.request.Request(ORDER + path, method=method)
    req.add_header("X-Internal-Key", INTERNAL_KEY)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as ex:
        try:
            return ex.code, json.loads(ex.read().decode())
        except Exception:  # noqa: BLE001
            return ex.code, {}


def retry_once():
    st, body = internal("POST", "/internal/orders/stock-release/retry?maxAttempts={}&limit=200".format(MAX_ATTEMPTS))
    if st != 200:
        raise RuntimeError("retry 接口 status={} body={}".format(st, body))
    return body.get("data") or {}


def state():
    out = sql(
        "SELECT status, stock_released, release_attempts FROM t_order WHERE order_no = '{}';".format(ORDER_NO)
    )
    if not out:
        return None
    parts = out.split("\t")
    return {"status": parts[0], "released": int(parts[1]), "attempts": int(parts[2])}


def in_stuck():
    st, body = internal("GET", "/internal/orders/stock-release/stuck?maxAttempts={}&limit=200".format(MAX_ATTEMPTS))
    if st != 200:
        raise RuntimeError("stuck 接口 status={}".format(st))
    return ORDER_NO in [i.get("orderNo") for i in (body.get("data") or [])]


def cleanup():
    sql("DELETE FROM t_order_item WHERE order_no LIKE '{}%';".format(PREFIX))
    sql("DELETE FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX))


def seed():
    cleanup()
    # 故意不造 t_order_item：这就是"明细缺失"的现场
    sql(
        "INSERT INTO t_order (id, order_no, user_id, total_amount, status, payment_no,"
        " stock_released, release_attempts, create_time, update_time, deleted, version) VALUES"
        " ({0}, '{1}', 2, 9.90, 'CANCELLED', NULL, 0, 0, NOW() - INTERVAL 30 MINUTE, NOW(), 0, 0);".format(
            BASE_ID + 1, ORDER_NO
        )
    )


def main():
    print("[A] 造单：CANCELLED / stock_released=0 / attempts=0，不给明细")
    seed()
    current = state()
    items = sql("SELECT COUNT(*) FROM t_order_item WHERE order_no = '{}';".format(ORDER_NO))
    if current and current["status"] == "CANCELLED" and current["attempts"] == 0 and items == "0":
        ok("A 造数", "无明细的待回补单")
    else:
        bad("A 造数", "订单 {} 明细数 {}".format(current, items))
        return finish()

    print("\n[B] 跑一轮回补：必须失败，不能标记已回补")
    summary = retry_once()
    current = state()
    print("    retry 返回 {}，订单 {}".format(summary, current))
    if summary.get("failed") == 1 and current and current["released"] == 0 and current["attempts"] == 1:
        ok("B 失败并计数", "failed=1 released=0 attempts=1")
    else:
        bad("B 失败并计数", "summary={} 订单={}".format(summary, current))

    print("\n[C] 再跑 4 轮：attempts 累积到 {}，仍在待回补状态".format(MAX_ATTEMPTS))
    for _ in range(4):
        retry_once()
    current = state()
    print("    订单 {}".format(current))
    if current and current["attempts"] == MAX_ATTEMPTS and current["released"] == 0:
        ok("C 累积到阈值", "attempts={} released=0".format(MAX_ATTEMPTS))
    else:
        bad("C 累积到阈值", "{}".format(current))

    print("\n[D] 出现在毒单清单里：人工能看到这单自动救不了")
    if in_stuck():
        ok("D 进入毒单清单", ORDER_NO)
    else:
        bad("D 进入毒单清单", "清单里没有 {}".format(ORDER_NO))

    print("\n[E] 重开后再跑一轮：仍然失败，不能把缺明细变成已回补")
    st, _ = internal("POST", "/internal/orders/stock-release/{}/reopen".format(ORDER_NO))
    after_reopen = state()
    summary = retry_once()
    current = state()
    print("    reopen status={} 重开后 {}，retry 返回 {}，订单 {}".format(st, after_reopen, summary, current))
    if (
        st == 200
        and after_reopen
        and after_reopen["attempts"] == 0
        and current
        and current["released"] == 0
        and current["attempts"] == 1
    ):
        ok("E 重开也救不了，但不假装", "attempts 0 → 1，released 仍为 0")
    else:
        bad("E 重开也救不了，但不假装", "status={} 订单={}".format(st, current))

    return finish()


def finish():
    try:
        cleanup()
    except Exception as exc:  # noqa: BLE001
        print("清理失败（不影响结论）: {}".format(exc))
    left = sql("SELECT COUNT(*) FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX))
    if left == "0":
        ok("F 测试数据已清理", "t_order / t_order_item 都无残留")
    else:
        bad("F 测试数据已清理", "还剩 {} 单".format(left))

    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())