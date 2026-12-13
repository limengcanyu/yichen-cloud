#!/usr/bin/env python3
"""我的订单列表的明细查询：一页 N 单必须只查一次数据库，不能 N+1。

`myOrders` 原来对每一单调一次 `itemsOf(orderNo)`：

    SELECT ... FROM t_order_item WHERE deleted = 0 AND (order_no = ?)

单条查询走 `idx_order_no` 只要零点几毫秒，所以接口本身看不出慢——但语句数是页大小的
线性函数，池连接占用和往返次数都是 N 倍，页大小一调大就暴露。

怎么量"到底发了几条 SQL"：用 MySQL 的 `performance_schema.events_statements_summary_by_digest`，
取所有 digest 里含 `t_order_item` 的 COUNT_STAR 之和，请求前后相减。比开 general_log
干净（不用改全局设置，也不留表），比靠耗时间接推断可靠（0.3ms 和 25×0.3ms 都测不准）。

    改前：一页 25 单 → 25 条语句
    改后：一页 25 单 → 1 条（IN (...) 一次拿回，按 order_no 分组）

造数直接写库（下单 25 次要好几秒，而且会被库存和限流牵扯），订单号前缀 `OD-NP-`，
id 基准 9.06e18——比真实雪花 id 大，所以按 id 倒序分页时这批一定落在第一页。

用法:
    python3 scripts/verify-order-list-nplus1.py
"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8088")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()

ORDER_SCHEMA = "yichen_order"
USER_SCHEMA = "yichen_user"
PREFIX = "OD-NP-"
BASE_ID = 9060000000000000000
PAGE_SIZE = 25
# 批量查询本身也可能被拆成几条（IN 列表按需分批不会到 25），给 3 条余量
MAX_ITEM_STATEMENTS = 3

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def sql(statement, schema):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", schema, "-e", statement],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def http(method, url, token=None, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as ex:
        try:
            return ex.code, json.loads(ex.read().decode())
        except Exception:  # noqa: BLE001
            return ex.code, {}


def login():
    st, body = http("POST", GATEWAY + "/api/auth/login", body={"username": "demo", "password": "admin123"})
    if st != 200:
        print("登录失败 status={}".format(st))
        sys.exit(1)
    return body["data"]["accessToken"]


def demo_user_id():
    return int(sql("SELECT id FROM t_user WHERE username = 'demo';", USER_SCHEMA))


def item_statements():
    """所有碰过 t_order_item 的语句累计次数。"""
    rows = sql(
        "SELECT COALESCE(SUM(COUNT_STAR), 0) FROM performance_schema.events_statements_summary_by_digest"
        " WHERE DIGEST_TEXT LIKE '%t_order_item%';",
        "mysql",
    )
    return int(rows)


def cleanup():
    sql("DELETE FROM t_order_item WHERE order_no LIKE '{}%';".format(PREFIX), ORDER_SCHEMA)
    sql("DELETE FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX), ORDER_SCHEMA)


def seed(user_id):
    cleanup()
    sql(
        "SET SESSION cte_max_recursion_depth = {0};"
        " INSERT INTO t_order (id, order_no, user_id, total_amount, status, payment_no,"
        " stock_released, release_attempts, create_time, update_time, deleted, version)"
        " WITH RECURSIVE seq AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM seq WHERE n < {1})"
        " SELECT {2} + n, CONCAT('{3}', n), {4}, 9.90, 'PAID', NULL, 0, 0,"
        " NOW() - INTERVAL n MINUTE, NOW(), 0, 0 FROM seq;"
        " INSERT INTO t_order_item (id, order_no, product_id, product_name, price, quantity,"
        " create_time, update_time, deleted, version)"
        " WITH RECURSIVE seq AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM seq WHERE n < {1})"
        " SELECT {5} + n, CONCAT('{3}', n), 1001, 'N+1 测试商品', 9.90, 1, NOW(), NOW(), 0, 0 FROM seq;".format(
            PAGE_SIZE + 1, PAGE_SIZE, BASE_ID, PREFIX, user_id, BASE_ID + 1_000_000_000
        ),
        ORDER_SCHEMA,
    )


def main():
    token = login()
    user_id = demo_user_id()

    print("\n[A] 造 {} 单（每单 1 件商品）给 demo 用户".format(PAGE_SIZE))
    seed(user_id)
    orders = sql("SELECT COUNT(*) FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX), ORDER_SCHEMA)
    items = sql("SELECT COUNT(*) FROM t_order_item WHERE order_no LIKE '{}%';".format(PREFIX), ORDER_SCHEMA)
    if orders == str(PAGE_SIZE) and items == str(PAGE_SIZE):
        ok("A 造数", "{} 单 / {} 条明细".format(orders, items))
    else:
        bad("A 造数", "{} 单 / {} 条明细".format(orders, items))
        return finish()

    print("\n[B] 请求第一页（pageSize={}），数一下明细查询发了几条".format(PAGE_SIZE))
    before = item_statements()
    st, body = http("GET", GATEWAY + "/api/orders?pageNum=1&pageSize={}".format(PAGE_SIZE), token=token)
    after = item_statements()
    delta = after - before
    print("    t_order_item 语句增量 = {}".format(delta))

    if st != 200:
        bad("B 列表接口可用", "status={}".format(st))
        return finish()

    if delta <= MAX_ITEM_STATEMENTS:
        ok("C 一页 {} 单只查 {} 次明细".format(PAGE_SIZE, delta), "改前是每单一条，共 {} 条".format(PAGE_SIZE))
    else:
        bad(
            "C 一页 {} 单只查 {} 次明细".format(PAGE_SIZE, delta),
            "语句数随页大小线性增长，还是 N+1",
        )

    data = body.get("data") or {}
    records = data.get("records") or []
    mine = [r for r in records if str(r.get("orderNo", "")).startswith(PREFIX)]
    if len(records) == PAGE_SIZE and len(mine) == PAGE_SIZE:
        ok("D 第一页返回 {} 单".format(PAGE_SIZE), "全部是本次造的单（id 最大，按 id 倒序排最前）")
    else:
        bad("D 第一页返回 {} 单".format(PAGE_SIZE), "实际 {} 单，其中造数单 {}".format(len(records), len(mine)))

    empty = [r.get("orderNo") for r in mine if not r.get("items")]
    if not empty:
        ok("E 每单都带出了明细", "批量查询没漏单")
    else:
        bad("E 每单都带出了明细", "这些单的 items 为空：{}".format(empty[:5]))

    return finish()


def finish():
    try:
        cleanup()
    except Exception as exc:  # noqa: BLE001
        print("清理失败（不影响结论）: {}".format(exc))
    left = sql("SELECT COUNT(*) FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX), ORDER_SCHEMA)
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