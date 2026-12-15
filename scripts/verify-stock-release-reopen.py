#!/usr/bin/env python3
"""库存回补毒单的活路：重开 → 定时任务重新捡起 → 补成功。

第六十五轮把毒单（`release_attempts >= 5`）列出来了，也给了手动重试接口，但那个接口只捞
`attempts < maxAttempts` 的单——列出来之后，没有任何办法把毒单放回自动重试队列，只能改库。
这和退款 FAILED 是同一类缺口，只是对象从钱换成了库存。

这轮补的入口：

    POST /internal/orders/stock-release/{orderNo}/reopen    attempts 归零

脚本走完整闭环：造毒单 → 确认清单能看到 → 手动跑一轮不动它 → 重开 → 再跑一轮补成功 → 从清单消失；
最后验证"已补上的单不许重开"（否则下一轮会多补一次库存）。

用法:
    python3 scripts/verify-stock-release-reopen.py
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
PREFIX = "OD-RR-"
BASE_ID = 9100000000000000000
MAX_ATTEMPTS = 5
ORDER_NO = PREFIX + "1"

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    # 没有这一行，CI 的 annotation 只有一句 "exit code 1"，看不出是哪个断言红的
    print("::error::{} — {}".format(name, detail))


def sql(statement, schema=ORDER_SCHEMA):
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


def retry_once():
    st, body = internal(
        "POST", "/internal/orders/stock-release/retry?maxAttempts={}&limit=200".format(MAX_ATTEMPTS)
    )
    if st != 200:
        raise RuntimeError("retry 接口 status={} body={}".format(st, body))
    return body.get("data") or {}


def cleanup():
    sql("DELETE FROM t_order_item WHERE order_no LIKE '{}%';".format(PREFIX))
    sql("DELETE FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX))


def seed():
    cleanup()
    sql(
        "INSERT INTO t_order (id, order_no, user_id, total_amount, status, payment_no,"
        " stock_released, release_attempts, create_time, update_time, deleted, version) VALUES"
        " ({0}, '{1}', 2, 9.90, 'CANCELLED', NULL, 0, {2}, NOW() - INTERVAL 30 MINUTE, NOW(), 0, 0);".format(
            BASE_ID + 1, ORDER_NO, MAX_ATTEMPTS
        )
    )
    sql(
        "INSERT INTO t_order_item (id, order_no, product_id, product_name, price, quantity,"
        " create_time, update_time, deleted, version) VALUES"
        " ({0}, '{1}', 1001, '回补重开测试', 9.90, 1, NOW(), NOW(), 0, 0);".format(BASE_ID + 1_000_000_001, ORDER_NO)
    )


def err_text(body):
    return str(body.get("message") or body.get("msg") or "")


def main():
    print("[A] 造毒单：CANCELLED / stock_released=0 / attempts={}".format(MAX_ATTEMPTS))
    seed()
    current = state()
    if current and current["status"] == "CANCELLED" and current["attempts"] == MAX_ATTEMPTS:
        ok("A 造数", current)
    else:
        bad("A 造数", "实际 {}".format(current))
        return finish()

    print("\n[B] 它出现在毒单清单里")
    if in_stuck():
        ok("B 出现在清单", ORDER_NO)
    else:
        bad("B 出现在清单", "清单里没有 {}".format(ORDER_NO))

    print("\n[C] 先证明它清不动：手动跑一轮回补，attempts 到顶的单不会被捞")
    summary = retry_once()
    current = state()
    print("    retry 返回 {}，库里 {}".format(summary, current))
    if current and current["attempts"] == MAX_ATTEMPTS and current["released"] == 0:
        ok("C 毒单清不动", "跑完仍是 attempts={} released=0".format(MAX_ATTEMPTS))
    else:
        bad("C 毒单清不动", "被动了？{}".format(current))

    print("\n[D] 重开：attempts 归零，仍留在待回补状态")
    st, body = internal("POST", "/internal/orders/stock-release/{}/reopen".format(ORDER_NO))
    current = state()
    print("    reopen status={} 库里 {}".format(st, current))
    if st == 200 and current and current["attempts"] == 0 and current["released"] == 0 and current["status"] == "CANCELLED":
        ok("D 重开成功", "attempts=0，状态不变")
    else:
        bad("D 重开成功", "status={} 库里={}".format(st, current))

    print("\n[E] 再跑一轮回补：这次它会被捞到并补成功")
    summary = retry_once()
    current = state()
    print("    retry 返回 {}，库里 {}".format(summary, current))
    if current and current["released"] == 1:
        ok("E 重开后补成功", "stock_released=1")
    else:
        bad("E 重开后补成功", "{}".format(current))

    print("\n[F] 补成功之后从毒单清单消失")
    if not in_stuck():
        ok("F 清单里已消失", "已回补的单不算毒单")
    else:
        bad("F 清单里已消失", "{} 还在清单里".format(ORDER_NO))

    print("\n[G] 已回补的单不许重开（否则下一轮会多补一次库存）")
    st, body = internal("POST", "/internal/orders/stock-release/{}/reopen".format(ORDER_NO))
    current = state()
    print("    reopen(已回补) status={} message={}".format(st, err_text(body)))
    if st != 200 and current and current["released"] == 1:
        ok("G 已回补拒绝重开", "released 仍是 1")
    else:
        bad("G 已回补拒绝重开", "status={} 库里={}".format(st, current))

    return finish()


def finish():
    try:
        cleanup()
    except Exception as exc:  # noqa: BLE001
        print("清理失败（不影响结论）: {}".format(exc))
    left = sql("SELECT COUNT(*) FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX))
    if left == "0":
        ok("H 测试数据已清理", "t_order / t_order_item 都无残留")
    else:
        bad("H 测试数据已清理", "还剩 {} 单".format(left))

    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())