#!/usr/bin/env python3
"""查询计划体检：退款重试那条 SQL 到底走不走索引。

`findRetryable` 是每 60 秒跑一次的：

    where status in ('REQUIRED','REFUNDING') and attempts < 3 and update_time < ?
    order by update_time asc, id asc limit 50

只有 `idx_status` 时，MySQL 按 status 过滤出几万行再 filesort，20 万行上是 75ms；
加单列 `idx_update_time` 之后，索引本身就是按时间有序的，limit 50 取到就停，3ms。

中间踩的坑：直觉上会加 `(status, update_time)` 复合索引，实测**没用**——status 是
IN (a, b)，拆成两个区间合并后不保证按 update_time 全局有序，仍然 filesort，
耗时和没有索引时一样。

脚本的耗时断言用「自己跟自己的 IGNORE INDEX 版本比」而不是绝对毫秒数：
CI 机器快慢差很多，绝对阈值要么假红要么形同虚设。

    A idx_update_time 存在
    B 造 10 万行真实分布的退款单
    C EXPLAIN 选中的是 idx_update_time
    D EXPLAIN 里没有 filesort
    E 查询返回 50 行，且都是待退款、attempts < 3
    F IGNORE INDEX 之后至少慢 3 倍（自校准，不依赖机器速度）
    G IGNORE INDEX 的 EXPLAIN 出现 filesort（说明 F 的对照确实退化了）
    H 清理

用法:
    python3 scripts/verify-query-plan.py
"""

import json
import os
import subprocess
import sys

COMPOSE = os.environ.get("COMPOSE", "docker compose -f docker-compose.yml").split()
SCHEMA = "yichen_payment"
ROWS = 100_000

# 与 RefundPersistService#findRetryable 生成的条件保持一致（含 MP 自动追加的 deleted = 0）
QUERY = (
    "SELECT id, refund_no, status, attempts, update_time FROM t_refund"
    " WHERE deleted = 0 AND status IN ('REQUIRED', 'REFUNDING') AND attempts < 3"
    " AND update_time < NOW() - INTERVAL 30 SECOND"
    " ORDER BY update_time ASC, id ASC LIMIT 50"
)
QUERY_NO_INDEX = QUERY.replace(" FROM t_refund", " FROM t_refund IGNORE INDEX (idx_update_time)")

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def sql(statement):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", SCHEMA, "-e", statement],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def explain(query):
    """返回 (使用的 key, 是否 filesort, 扫描行数估算)。

    mysql -B 会把 JSON 里的换行转义成字面量 \\n，先还原再解析；
    filesort 标记在 query_block.ordering_operation 里而不是 table 里，所以要整棵树走一遍。
    """
    raw = sql("EXPLAIN FORMAT=JSON " + query).replace("\\n", "\n").replace('\\"', '"')
    plan = json.loads(raw)
    found = {"key": None, "filesort": False, "rows": None}

    def walk(node):
        if isinstance(node, dict):
            if node.get("using_filesort") is True:
                found["filesort"] = True
            if "table_name" in node and found["key"] is None:
                found["key"] = node.get("key")
                found["rows"] = node.get("rows_examined_per_scan")
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(plan)
    return found["key"], found["filesort"], found["rows"]


def duration_seconds(query):
    """用 profiling 拿服务端真实耗时，避开 mysql 客户端启动那几十毫秒的噪音。

    查询本身包进 SET @c = (...)，结果不回显——否则 SHOW PROFILES 的输出里会混进
    业务结果行，"第一列是数字"的解析就会把某个 refund_no 当耗时。
    """
    out = sql("SET profiling = 1; SET @c = (SELECT COUNT(*) FROM ({} ) x); SHOW PROFILES;".format(query))
    # SHOW PROFILES: Query_ID  Duration  Query
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].isdigit():
            return float(parts[1])
    raise RuntimeError("拿不到 profiling 结果")


def seed():
    sql(
        "SET SESSION cte_max_recursion_depth = {};".format(ROWS + 1)
        + " INSERT INTO t_refund (id, refund_no, order_no, payment_no, amount, status, attempts,"
        " create_time, update_time, deleted, version)"
        " WITH RECURSIVE seq AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM seq WHERE n < {})".format(ROWS)
        + " SELECT 9200000000000000000 + n, CONCAT('RF-QP-', n), CONCAT('OD-QP-', n), CONCAT('PAY-QP-', n), 1.00,"
        " CASE WHEN n % 20 = 0 THEN 'REFUNDING' WHEN n % 20 = 1 THEN 'REQUIRED'"
        " WHEN n % 10 = 2 THEN 'FAILED' ELSE 'REFUNDED' END,"
        " 0, NOW() - INTERVAL (n % 20000) MINUTE, NOW() - INTERVAL (n % 20000) MINUTE, 0, 0"
        " FROM seq;"
        " ANALYZE TABLE t_refund;"
    )


def cleanup():
    sql("DELETE FROM t_refund WHERE refund_no LIKE 'RF-QP-%';")


def main():
    cleanup()

    # A 索引存在
    key = sql(
        "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS"
        " WHERE TABLE_SCHEMA = '{}' AND TABLE_NAME = 't_refund' AND INDEX_NAME = 'idx_update_time';".format(SCHEMA)
    )
    has_index = key == "idx_update_time"
    if has_index:
        ok("A idx_update_time 存在", "单列，排序键必须是索引首列")
    else:
        bad("A idx_update_time 存在", "t_refund 上没有这个索引（schema 未执行 ALTER？）")
        # 不在这里退出：换成了 (status, update_time) 之类"看着合理"的索引时，
        # 后面的 C/D/F 能给出更具体的证据（filesort、倍数上不去）

    # B 造 10 万行
    seed()
    total = sql("SELECT COUNT(*) FROM t_refund WHERE refund_no LIKE 'RF-QP-%';")
    if total == str(ROWS):
        ok("B 造了 {} 行".format(ROWS), "REFUNDED 80% / FAILED 15% / REFUNDING 5% / REQUIRED 5%")
    else:
        bad("B 造了 {} 行".format(ROWS), "实际 {}".format(total))
        cleanup()
        return finish()

    # C/D 执行计划
    used_key, filesort, rows = explain(QUERY)
    if used_key == "idx_update_time":
        ok("C 选中 idx_update_time", "rows_examined≈{}".format(rows))
    else:
        # 同样不退出：把 D（filesort）和 F（倍数）一起跑出来，证据才完整
        bad("C 选中 idx_update_time", "实际用了 {}".format(used_key or "全表 / idx_status"))

    if not filesort:
        ok("D 没有 filesort", "排序由索引顺序提供，limit 50 取到就停")
    else:
        bad("D 没有 filesort", "排序仍在内存里做，行数一多就会拖慢")

    # E 结果语义
    lines = [ln for ln in sql(QUERY).splitlines() if ln.strip()]
    bad_rows = []
    for ln in lines:
        parts = ln.split("\t")
        if len(parts) < 4:
            continue
        status, attempts = parts[2], int(parts[3])
        if status not in ("REQUIRED", "REFUNDING") or attempts >= 3:
            bad_rows.append(ln)
    if len(lines) == 50 and not bad_rows:
        ok("E 返回 50 行且都合规", "全部 REFUNDING/REQUIRED 且 attempts<3")
    else:
        bad("E 返回 50 行且都合规", "行数={} 不合规={}".format(len(lines), bad_rows[:2]))

    # F 自校准的耗时对比：同一台机器上，忽略索引的版本至少慢 3 倍。
    # 索引本身不存在时没必要测——IGNORE INDEX 一个不存在的键会直接报 1176。
    if not has_index:
        print("[SKIP] F/G — idx_update_time 不存在，没有可忽略的对象（A/C 已经红了）")
        cleanup()
        return finish()

    fast = duration_seconds(QUERY)
    slow = duration_seconds(QUERY_NO_INDEX)
    if slow >= fast * 3:
        ok(
            "F 忽略索引后明显变慢",
            "有索引 {:.1f}ms，忽略索引 {:.1f}ms（{:.0f} 倍）".format(fast * 1000, slow * 1000, slow / fast if fast else 0),
        )
    else:
        bad(
            "F 忽略索引后明显变慢",
            "有索引 {:.1f}ms，忽略索引 {:.1f}ms——索引没起作用或数据量太小".format(fast * 1000, slow * 1000),
        )

    # G 对照组确实退化了（不然 F 的对比没意义）
    _, slow_filesort, slow_rows = explain(QUERY_NO_INDEX)
    if slow_filesort:
        ok("G 忽略索引后出现 filesort", "rows_examined≈{}".format(slow_rows))
    else:
        bad("G 忽略索引后出现 filesort", "对照组没有退化，F 的倍数不可信")

    # H 清理
    cleanup()
    left = sql("SELECT COUNT(*) FROM t_refund WHERE refund_no LIKE 'RF-QP-%';")
    if left == "0":
        ok("H 测试数据已清理", "0 条残留")
    else:
        bad("H 测试数据已清理", "还剩 {} 条".format(left))

    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())