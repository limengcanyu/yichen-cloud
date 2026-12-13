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
    I 造 20 万行支付单（其中 2 万落在最近 60 分钟）
    J 主动查单走 idx_status_create，而不是主键倒序扫
    K IGNORE INDEX 之后至少慢 3 倍
    L 僵尸清理按 id 正序扫，没有 filesort
    M 清理

造数清理放在 finally 里：脚本一次要往库里塞 30 万行，中断（EXPLAIN 报错、Ctrl-C、
CI 超时）之后必须自己收走，否则后面的验证脚本会被这批数据干扰。

用法:
    python3 scripts/verify-query-plan.py
"""

import json
import os
import signal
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


def sql(statement, schema=SCHEMA):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", schema, "-e", statement],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def explain(query, schema=SCHEMA):
    """返回 (使用的 key, 是否 filesort, 扫描行数估算)。

    mysql -B 会把 JSON 里的换行转义成字面量 \\n，先还原再解析；
    filesort 标记在 query_block.ordering_operation 里而不是 table 里，所以要整棵树走一遍。
    """
    raw = sql("EXPLAIN FORMAT=JSON " + query, schema=schema).replace("\\n", "\n").replace('\\"', '"')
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


def duration_seconds(query, repeats=3, schema=SCHEMA):
    """用 profiling 拿服务端真实耗时，避开 mysql 客户端启动那几十毫秒的噪音。

    查询本身包进 SET @c = (...)，结果不回显——否则 SHOW PROFILES 的输出里会混进
    业务结果行，"第一列是数字"的解析就会把某个 refund_no 当耗时。

    跑 3 次取最小值：走索引那条本来就快（0.2~0.5ms），一次采样的抖动足以让倍数乱跳。
    最小值最接近"这条查询的真实成本"，受别的进程干扰也最小。
    """
    best = None
    for _ in range(repeats):
        out = sql(
            "SET profiling = 1; SET @c = (SELECT COUNT(*) FROM ({} ) x); SHOW PROFILES;".format(query),
            schema=schema,
        )
        # SHOW PROFILES: Query_ID  Duration  Query
        value = None
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].isdigit():
                value = float(parts[1])
                break
        if value is None:
            raise RuntimeError("拿不到 profiling 结果")
        best = value if best is None else min(best, value)
    return best


def slower_enough(fast, slow, ratio):
    """走索引的那条快到 1ms 以下时，倍数没有意义——分母是噪声。

    这时改判绝对值：慢的那条至少要 5ms。CI 的机器负载忽高忽低，只看倍数会随机红
    （第 29 步在 CI 上红过一次，fast=0.3ms 时 slow 抖动到 0.8ms 就"不到 3 倍"了）。
    """
    if fast < 0.002:
        return slow >= 0.005
    return slow >= fast * ratio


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
    """清掉造数，返回这次清掉了多少行。

    返回值不是给断言用的：它是"上一轮没清干净"的证据。手工造的 20 万行支付单曾经
    留了一整天才被发现（把 verify-pay-query.py 的真实测试单挤到了 500 笔之后），
    所以开跑先把残留报出来，而不是默默再清一次。
    """
    left_refund = int(sql("SELECT COUNT(*) FROM t_refund WHERE refund_no LIKE 'RF-QP-%';"))
    left_pay = int(sql("SELECT COUNT(*) FROM t_payment WHERE payment_no LIKE 'PAY-QP-%';"))
    left_order = int(sql("SELECT COUNT(*) FROM t_order WHERE order_no LIKE 'OD-QP-%';", schema=ORDER_SCHEMA))
    sql("DELETE FROM t_refund WHERE refund_no LIKE 'RF-QP-%';")
    sql("DELETE FROM t_payment WHERE payment_no LIKE 'PAY-QP-%';")
    sql("DELETE FROM t_order WHERE order_no LIKE 'OD-QP-%';", schema=ORDER_SCHEMA)
    return left_refund + left_pay + left_order


PAY_ROWS = 200_000
# 与 PaymentPersistService#findStaleWaiting 一致（排序键已改成 create_time desc, id desc）
PAY_QUERY = (
    "SELECT id, payment_no, status, create_time FROM t_payment"
    " WHERE deleted = 0 AND status IN ('WAIT_PAY', 'CLOSED')"
    " AND create_time < NOW() - INTERVAL 2 MINUTE AND create_time >= NOW() - INTERVAL 30 MINUTE"
    " ORDER BY create_time DESC, id DESC LIMIT 50"
)
PAY_QUERY_NO_INDEX = PAY_QUERY.replace(" FROM t_payment", " FROM t_payment IGNORE INDEX (idx_status_create)")
# 僵尸清理：status 等值 + create_time 上限 + (create_time, id) 双列游标。
# 排序键必须和索引顺序一致（idx_status_create 提供 status 等值 + create_time 有序），
# 否则优化器只能在"PRIMARY 正序扫穿"和"索引取全部候选再 Sort"之间挑，两个都不好。
ZOMBIE_QUERY = (
    "SELECT id, payment_no FROM t_payment WHERE deleted = 0 AND status = 'WAIT_PAY'"
    " AND create_time < NOW() - INTERVAL 60 MINUTE"
    " AND (create_time > '1970-01-01 00:00:00'"
    " OR (create_time = '1970-01-01 00:00:00' AND id > 0))"
    " ORDER BY create_time ASC, id ASC LIMIT 100"
)
# 上一版写法，只留作日志里的耗时对照，不参与断言：优化器在这份数据上可能选 PRIMARY
# 正序扫（提前停，一样快），也可能选 idx_status_create 再 Sort（取全部候选再排，慢）。
ZOMBIE_QUERY_ORDER_BY_ID = (
    "SELECT id, payment_no FROM t_payment WHERE deleted = 0 AND status = 'WAIT_PAY'"
    " AND create_time < NOW() - INTERVAL 60 MINUTE AND id > 0 ORDER BY id ASC LIMIT 100"
)

ORDER_SCHEMA = "yichen_order"
ORDER_ROWS = 200_000
# 与 OrderPersistService#findStockReleasePending 一致：只捞"已关单但库存没回补"的，
# 这类单在真实库里是极少数，绝大多数 CANCELLED 都是 stock_released=1。
RELEASE_QUERY = (
    "SELECT id, order_no FROM t_order WHERE deleted = 0 AND status = 'CANCELLED'"
    " AND stock_released = 0 AND release_attempts < 3 ORDER BY id ASC LIMIT 50"
)
RELEASE_QUERY_NO_INDEX = RELEASE_QUERY.replace(
    " FROM t_order", " FROM t_order IGNORE INDEX (idx_release_pending)"
)


def seed_orders():
    """造 20 万单，分布照着真实库来：CANCELLED 占八成多且都已回补库存。

    只在末尾放 3 条"关单了但没回补"的——这正是回补任务要找的单。数量少才接近真实：
    绝大多数订单要么没取消，要么取消时库存就补上了。
    """
    sql(
        "SET SESSION cte_max_recursion_depth = {0};".format(ORDER_ROWS + 1)
        + " INSERT INTO t_order (id, order_no, user_id, total_amount, status, payment_no,"
        " stock_released, release_attempts, create_time, update_time, deleted, version)"
        " WITH RECURSIVE seq AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM seq WHERE n < {0})".format(ORDER_ROWS)
        + " SELECT 9050000000000000000 + n, CONCAT('OD-QP-', n), 1 + (n % 500), 1.00,"
        " CASE WHEN n % 100 < 88 THEN 'CANCELLED' WHEN n % 100 < 98 THEN 'PAID' ELSE 'PENDING_PAYMENT' END,"
        " NULL, CASE WHEN n % 100 < 88 THEN 1 ELSE 0 END, 0,"
        " NOW() - INTERVAL (n % 100000) MINUTE, NOW(), 0, 0 FROM seq;"
        " INSERT INTO t_order (id, order_no, user_id, total_amount, status, stock_released,"
        " release_attempts, create_time, update_time, deleted, version) VALUES"
        " (9050000000000200001, 'OD-QP-STUCK-1', 1, 1.00, 'CANCELLED', 0, 1, NOW(), NOW(), 0, 0),"
        " (9050000000000200002, 'OD-QP-STUCK-2', 1, 1.00, 'CANCELLED', 0, 1, NOW(), NOW(), 0, 0),"
        " (9050000000000200003, 'OD-QP-STUCK-3', 1, 1.00, 'CANCELLED', 0, 2, NOW(), NOW(), 0, 0);"
        " ANALYZE TABLE t_order;",
        schema=ORDER_SCHEMA,
    )


def seed_payments():
    sql(
        "SET SESSION cte_max_recursion_depth = {0};".format(PAY_ROWS + 1)
        + " INSERT INTO t_payment (id, payment_no, order_no, user_id, amount, status, channel,"
        " create_time, update_time, deleted, version)"
        " WITH RECURSIVE seq AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM seq WHERE n < {0})".format(PAY_ROWS)
        + " SELECT 9000000000000000000 + n, CONCAT('PAY-QP-', n), CONCAT('OD-PAYQP-', n), 1, 1.00,"
        " CASE WHEN n % 20 < 3 THEN 'WAIT_PAY' WHEN n % 20 < 5 THEN 'CLOSED'"
        " WHEN n % 10 = 5 THEN 'FAILED' ELSE 'SUCCESS' END, 'mock',"
        " CASE WHEN n <= 20000 THEN NOW() - INTERVAL (n % 60) MINUTE"
        "      WHEN n <= 60000 THEN NOW() - INTERVAL (n % 1440) MINUTE"
        "      ELSE NOW() - INTERVAL 30 DAY - INTERVAL (n % 100000) MINUTE END,"
        " NOW(), 0, 0 FROM seq;"
        " ANALYZE TABLE t_payment;"
    )


def main():
    stale = cleanup()
    if stale:
        print("  注意：清掉了上次留下的 {} 行造数（上一次没跑完？）".format(stale))
    # 造数清理放 finally：脚本可能因为 EXPLAIN 失败、Ctrl-C、CI 超时在任何一处中断，
    # 而它一次要往库里塞 30 万行。没有 finally 的话，中断点之后的所有验证都会被这批
    # 数据干扰——上一轮就因此假红过一次。
    try:
        return run_checks()
    except KeyboardInterrupt:
        print("\n中断，正在清理造数…")
        return 130
    finally:
        cleanup()


def run_checks():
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
    if slower_enough(fast, slow, 3):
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

    # H 清理（t_refund 部分；t_payment 留到 M 一起清）
    sql("DELETE FROM t_refund WHERE refund_no LIKE 'RF-QP-%';")
    left = sql("SELECT COUNT(*) FROM t_refund WHERE refund_no LIKE 'RF-QP-%';")
    if left == "0":
        ok("H 测试数据已清理", "0 条残留")
    else:
        bad("H 测试数据已清理", "还剩 {} 条".format(left))

    # I 造支付单
    seed_payments()
    pay_total = sql("SELECT COUNT(*) FROM t_payment WHERE payment_no LIKE 'PAY-QP-%';")
    if pay_total == str(PAY_ROWS):
        ok("I 造了 {} 行支付单".format(PAY_ROWS), "2 万行落在最近 60 分钟，窗口内约 2900 笔")
    else:
        bad("I 造了 {} 行支付单".format(PAY_ROWS), "实际 {}".format(pay_total))
        return finish()

    # J 主动查单执行计划
    pay_key, pay_filesort, pay_rows = explain(PAY_QUERY)
    if pay_key == "idx_status_create":
        ok("J 主动查单走 idx_status_create", "rows_examined≈{}".format(pay_rows))
    else:
        bad(
            "J 主动查单走 idx_status_create",
            "实际用了 {}，rows≈{}（主键倒序扫会在积压时扫穿全表）".format(pay_key or "全表", pay_rows),
        )

    pay_fast = duration_seconds(PAY_QUERY)
    pay_slow = duration_seconds(PAY_QUERY_NO_INDEX)
    if slower_enough(pay_fast, pay_slow, 5):
        ok(
            "K 忽略索引后明显变慢",
            "{:.1f}ms → {:.1f}ms（{:.0f} 倍）".format(
                pay_fast * 1000, pay_slow * 1000, pay_slow / pay_fast if pay_fast else 0
            ),
        )
    else:
        bad(
            "K 忽略索引后明显变慢",
            "{:.1f}ms → {:.1f}ms（不到 5 倍）——改排序键没起作用？".format(pay_fast * 1000, pay_slow * 1000),
        )

    # L 僵尸清理：既要走对索引，也不能有 filesort。
    # 只判"没有 filesort"不够——走 PRIMARY 正序扫同样没有 filesort，但要扫穿全表。
    zombie_key, zombie_filesort, zombie_rows = explain(ZOMBIE_QUERY)
    if zombie_key == "idx_status_create" and not zombie_filesort:
        ok("L 僵尸清理走 idx_status_create 且无 filesort", "rows≈{}".format(zombie_rows))
    elif zombie_key != "idx_status_create":
        bad(
            "L 僵尸清理走 idx_status_create 且无 filesort",
            "实际用了 {}，rows≈{}（排序键和索引顺序对不上）".format(zombie_key or "全表", zombie_rows),
        )
    else:
        bad("L 僵尸清理走 idx_status_create 且无 filesort", "排序在内存里做，rows≈{}".format(zombie_rows))

    # L2 取一批的速度：这里判绝对值不判倍数。旧写法走 PRIMARY 时同样能提前停，
    # 倍数完全取决于优化器当次的选择，断言倍数会在 CI 上随机红。
    zombie_now = duration_seconds(ZOMBIE_QUERY)
    zombie_old = duration_seconds(ZOMBIE_QUERY_ORDER_BY_ID)
    if zombie_now < 0.005:
        ok(
            "L2 僵尸清理取一批 < 5ms",
            "{:.3f}ms（按 id 排序的旧写法 {:.3f}ms）".format(zombie_now * 1000, zombie_old * 1000),
        )
    else:
        bad("L2 僵尸清理取一批 < 5ms", "{:.3f}ms，扫描没有在下发 limit 处停下".format(zombie_now * 1000))

    # N 库存回补重试：status + stock_released 两个等值 + order by id，
    # 没有 (status, stock_released, id) 时只能按 PRIMARY 正序扫穿全表。
    seed_orders()
    n_orders = sql("SELECT COUNT(*) FROM t_order WHERE order_no LIKE 'OD-QP-%';", schema=ORDER_SCHEMA)
    ok("N1 造了 {} 行订单".format(n_orders), "CANCELLED 88% 且都已回补库存，末尾 3 条待回补")

    idx = sql(
        "SELECT COUNT(*) FROM information_schema.statistics"
        " WHERE table_schema = '{}' AND table_name = 't_order'"
        " AND index_name = 'idx_release_pending';".format(ORDER_SCHEMA),
        schema=ORDER_SCHEMA,
    )
    if idx == "3":
        ok("N2 idx_release_pending 存在", "(status, stock_released, id) 三列")
    else:
        bad("N2 idx_release_pending 存在", "索引列数={}（期望 3，schema 没同步？）".format(idx))

    release_key, release_filesort, release_rows = explain(RELEASE_QUERY, schema=ORDER_SCHEMA)
    if release_key == "idx_release_pending" and not release_filesort:
        ok("N3 回补候选走 idx_release_pending 且无 filesort", "rows≈{}".format(release_rows))
    elif release_key != "idx_release_pending":
        bad(
            "N3 回补候选走 idx_release_pending 且无 filesort",
            "实际用了 {}，rows≈{}（又在扫全表了？）".format(release_key or "全表", release_rows),
        )
    else:
        bad("N3 回补候选走 idx_release_pending 且无 filesort", "排序在内存里做，rows≈{}".format(release_rows))

    release_now = duration_seconds(RELEASE_QUERY, schema=ORDER_SCHEMA)
    release_old = duration_seconds(RELEASE_QUERY_NO_INDEX, schema=ORDER_SCHEMA)
    if release_now < 0.005:
        ok(
            "N4 回补候选取一批 < 5ms",
            "{:.3f}ms（忽略索引、扫全表 {:.1f}ms）".format(release_now * 1000, release_old * 1000),
        )
    else:
        bad("N4 回补候选取一批 < 5ms", "{:.3f}ms，索引没起作用".format(release_now * 1000))

    # M 清理
    cleanup()
    left_refund = sql("SELECT COUNT(*) FROM t_refund WHERE refund_no LIKE 'RF-QP-%';")
    left_pay = sql("SELECT COUNT(*) FROM t_payment WHERE payment_no LIKE 'PAY-QP-%';")
    left_order = sql("SELECT COUNT(*) FROM t_order WHERE order_no LIKE 'OD-QP-%';", schema=ORDER_SCHEMA)
    if left_refund == "0" and left_pay == "0" and left_order == "0":
        ok("M 测试数据已清理", "t_refund / t_payment / t_order 都无残留")
    else:
        bad(
            "M 测试数据已清理",
            "退款 {} 条、支付 {} 条、订单 {} 条".format(left_refund, left_pay, left_order),
        )

    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


def _terminate(signum, frame):
    """CI 超时杀进程、timeout 命令、kill 默认发的都是 SIGTERM。

    不转成 KeyboardInterrupt 的话 finally 不会执行，30 万行造数就留在库里了——
    而这个脚本恰恰是在 CI 上最容易超时的那类（造 30 万行 + 两次 EXPLAIN）。
    """
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _terminate)
    sys.exit(main())