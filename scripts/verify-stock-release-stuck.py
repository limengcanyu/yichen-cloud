#!/usr/bin/env python3
"""库存回补"重试到顶"的单：必须能被列出来、必须有手动重试的入口。

`retryStockRelease()` 每轮捞的是 `release_attempts < MAX(5)` 的单。5 次都失败之后，这一单
就从所有查询里消失了——注释写着"超阈值留给人工"，但没有人能拿到这份清单：没有接口、
没有指标、没有日志。库存永远少着，对账也看不出来（对账只查 DEDUCT 有没有对应订单）。

这轮补的就是这个出口：

    GET  /internal/orders/stock-release/stuck?maxAttempts=&limit=   重试到顶的单
    POST /internal/orders/stock-release/retry?maxAttempts=&limit=   手动跑一轮回补

造数直接写库（4 单：2 条正常待回补 attempts=1、2 条毒单 attempts=5），前缀 `OD-SR-`。
正常单的明细指向 product 1001，库存服务没有这条 DEDUCT 流水会 warn 跳过并返回成功——
正好不需要额外造库存流水，也让"被处理"这件事可断言。

用法:
    python3 scripts/verify-stock-release-stuck.py
"""

import argparse
import json
import os
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request

ORDER = os.environ.get("ORDER_URL", "http://127.0.0.1:8204")
INTERNAL_KEY = os.environ.get("INTERNAL_KEY", "yichen-internal-dev-key")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()

ORDER_SCHEMA = "yichen_order"
# 第一百一十六轮：CI 上这一步曾以 1 秒的速度红过一次，而 job 日志匿名读不到（403），
# 只能靠"脚本自己说清楚哪里断了"。服务名做成可覆盖，是为了负向能假装 MySQL 不存在。
MYSQL_SERVICE = os.environ.get("MYSQL_SERVICE", "mysql")
MYSQL_WAIT = 20
PREFIX = "OD-SR-"
BASE_ID = 9070000000000000000
# 与 OrderTimeoutCloseJob.MAX_RELEASE_ATTEMPTS 一致；脚本里硬编码是刻意的：
# 阈值一旦被改小/改大，这里的断言会立刻暴露，比读配置更能防"悄悄改坏"
MAX_ATTEMPTS = 5
NORMAL_ORDERS = ["OD-SR-1", "OD-SR-2"]
STUCK_ORDERS = ["OD-SR-3", "OD-SR-4"]

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def compose_out(*args, timeout=60):
    r = subprocess.run([*COMPOSE, *args], capture_output=True, text=True, timeout=timeout)
    return (r.stdout + r.stderr).strip()


def sql(statement, schema=ORDER_SCHEMA):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", MYSQL_SERVICE, "mysql", "-uroot", "-pyichen123456", "-N", "-B",
         schema, "-e", statement],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        # 只写 "SQL 失败" 的报错，在一秒就红的时候等于什么都没说：
        # 到底是连不上、表不存在，还是语句写错了？把语句头一段和 stderr 一起抛出来。
        head = " ".join(statement.split())[:90]
        raise RuntimeError("SQL 失败 [{}] -> {} | stderr: {}".format(
            head, r.returncode, r.stderr.strip()[:400]))
    return r.stdout.strip()


def mysql_alive():
    """MySQL 连不上时，把"容器在不在、最近日志说了什么"一起打出来。"""
    for _ in range(MYSQL_WAIT):
        r = subprocess.run(
            [*COMPOSE, "exec", "-T", MYSQL_SERVICE, "mysql", "-uroot", "-pyichen123456", "-N", "-B", "-e", "SELECT 1"],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode == 0 and r.stdout.strip() == "1":
            return True, ""
        last = r.stderr.strip()[:200]
        if "no such service" in last:
            break  # 服务名都写错了，再等也没用
        time.sleep(1)
    dump = []
    dump.append("ps: " + compose_out("ps", MYSQL_SERVICE)[:600])
    dump.append("logs: " + compose_out("logs", "--tail", "40", MYSQL_SERVICE)[-1500:])
    return False, "{} | {}".format(last, " || ".join(dump))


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


def stuck_list(max_attempts, limit=100):
    st, body = internal("GET", "/internal/orders/stock-release/stuck?maxAttempts={}&limit={}".format(max_attempts, limit))
    if st != 200:
        raise RuntimeError("stuck 接口 status={} body={}".format(st, body))
    return [item.get("orderNo") for item in (body.get("data") or [])]


def cleanup():
    sql("DELETE FROM t_order_item WHERE order_no LIKE '{}%';".format(PREFIX))
    sql("DELETE FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX))


def seed():
    cleanup()
    # 4 单：奇数位正常（attempts=1），毒单（attempts=5）单独插，便于阅读
    sql(
        "INSERT INTO t_order (id, order_no, user_id, total_amount, status, payment_no,"
        " stock_released, release_attempts, create_time, update_time, deleted, version) VALUES"
        " ({0}, 'OD-SR-1', 2, 9.90, 'CANCELLED', NULL, 0, 1, NOW() - INTERVAL 3 MINUTE, NOW(), 0, 0),"
        " ({1}, 'OD-SR-2', 2, 9.90, 'CANCELLED', NULL, 0, 1, NOW() - INTERVAL 2 MINUTE, NOW(), 0, 0),"
        " ({2}, 'OD-SR-3', 2, 9.90, 'CANCELLED', NULL, 0, 5, NOW() - INTERVAL 2 MINUTE, NOW(), 0, 0),"
        " ({3}, 'OD-SR-4', 2, 9.90, 'CANCELLED', NULL, 0, 5, NOW() - INTERVAL 1 MINUTE, NOW(), 0, 0);".format(
            BASE_ID + 1, BASE_ID + 2, BASE_ID + 3, BASE_ID + 4
        )
    )
    sql(
        "INSERT INTO t_order_item (id, order_no, product_id, product_name, price, quantity,"
        " create_time, update_time, deleted, version) VALUES"
        " ({0}, 'OD-SR-1', 1001, '回补测试商品', 9.90, 1, NOW(), NOW(), 0, 0),"
        " ({1}, 'OD-SR-2', 1001, '回补测试商品', 9.90, 1, NOW(), NOW(), 0, 0),"
        " ({2}, 'OD-SR-3', 1001, '回补测试商品', 9.90, 1, NOW(), NOW(), 0, 0),"
        " ({3}, 'OD-SR-4', 1001, '回补测试商品', 9.90, 1, NOW(), NOW(), 0, 0);".format(
            BASE_ID + 1_000_000_001, BASE_ID + 1_000_000_002, BASE_ID + 1_000_000_003, BASE_ID + 1_000_000_004
        )
    )


def state(order_nos):
    """orderNo -> (status, stock_released, release_attempts)"""
    rows = sql(
        "SELECT order_no, status, stock_released, release_attempts FROM t_order"
        " WHERE order_no IN ({});".format(",".join("'{}'".format(n) for n in order_nos))
    )
    out = {}
    for line in rows.splitlines():
        parts = line.split("\t")
        if len(parts) == 4:
            out[parts[0]] = (parts[1], int(parts[2]), int(parts[3]))
    return out


def main():
    alive, why = mysql_alive()
    if not alive:
        bad("A0 MySQL 可达", "{} 秒内连不上 mysql 服务 `{}`；{}".format(MYSQL_WAIT, MYSQL_SERVICE, why))
        return 1
    ok("A0 MySQL 可达", "SELECT 1 通（服务名 {}）".format(MYSQL_SERVICE))

    print("[A] 造数：2 条正常待回补（attempts=1）+ 2 条毒单（attempts={}）".format(MAX_ATTEMPTS))
    cleanup()
    seed()
    total = sql("SELECT COUNT(*) FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX))
    if total == "4":
        ok("A 造数", "4 单 / 4 条明细")
    else:
        bad("A 造数", "只造出 {} 单".format(total))
        return finish()

    print("\n[B] 毒单清单必须只含 attempts 到顶的，正常待回补的不能混进来")
    listed = stuck_list(MAX_ATTEMPTS)
    mine = sorted(n for n in listed if n.startswith(PREFIX))
    if mine == STUCK_ORDERS:
        ok("B 清单命中毒单", "列出 {}".format(mine))
    else:
        bad("B 清单命中毒单", "期望 {}，实际 {}".format(STUCK_ORDERS, mine))

    print("\n[C] 阈值边界：maxAttempts=6 时 attempts=5 的单不算到顶")
    listed6 = stuck_list(MAX_ATTEMPTS + 1)
    leaked = sorted(n for n in listed6 if n.startswith(PREFIX))
    if leaked == []:
        ok("C 阈值是 >=", "attempts=5 < 6，不出现")
    else:
        bad("C 阈值是 >=", "attempts=5 的单被当成 >= {} 列出来了：{}".format(MAX_ATTEMPTS + 1, leaked))

    print("\n[D] 手动跑一轮回补：正常单被处理，毒单不动")
    st, body = internal(
        "POST", "/internal/orders/stock-release/retry?maxAttempts={}&limit=100".format(MAX_ATTEMPTS)
    )
    retry = body.get("data") or {}
    print("    retry 返回 status={} {}".format(st, retry))
    if st == 200 and retry.get("scanned", 0) >= len(NORMAL_ORDERS) and retry.get("stuck", 0) >= len(STUCK_ORDERS):
        ok("D 手动触发可用", "scanned={} released={} stuck={}".format(
            retry.get("scanned"), retry.get("released"), retry.get("stuck")))
    else:
        bad("D 手动触发可用", "status={} 返回={}".format(st, retry))

    after = state(NORMAL_ORDERS + STUCK_ORDERS)
    normal_done = [n for n in NORMAL_ORDERS if after.get(n, ("", 0, 0))[1] == 1]
    if len(normal_done) == len(NORMAL_ORDERS):
        ok("E 正常单回补成功", "两单 stock_released 都变成 1")
    else:
        bad("E 正常单回补成功", "还没补上的单 {}，当前状态 {}".format(
            [n for n in NORMAL_ORDERS if n not in normal_done],
            [after.get(n) for n in NORMAL_ORDERS]))

    stuck_untouched = [
        n for n in STUCK_ORDERS if after.get(n, ("", 0, 0))[1] == 0 and after.get(n, ("", 0, 0))[2] == MAX_ATTEMPTS
    ]
    if len(stuck_untouched) == len(STUCK_ORDERS):
        ok("F 毒单未被误碰", "stock_released 仍是 0、attempts 仍是 {}".format(MAX_ATTEMPTS))
    else:
        bad("F 毒单未被误碰", "当前 {}".format({n: after.get(n) for n in STUCK_ORDERS}))

    print("\n[G] 回补跑完，毒单仍在清单里（出口是持久的，不是一次性快照）")
    listed_after = sorted(n for n in stuck_list(MAX_ATTEMPTS) if n.startswith(PREFIX))
    if listed_after == STUCK_ORDERS:
        ok("G 清单仍在", "{}".format(listed_after))
    else:
        bad("G 清单仍在", "期望 {}，实际 {}".format(STUCK_ORDERS, listed_after))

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
    parser = argparse.ArgumentParser()
    parser.add_argument("--negative", action="store_true",
                        help="假装 mysql 服务不存在，验证 A0 会把容器状态和日志打出来")
    ARGS = parser.parse_args()
    if ARGS.negative:
        MYSQL_SERVICE = os.environ["MYSQL_SERVICE"] = "mysql-typo"
        print("[NEG] 负向一：把服务名换成不存在的 {}，A0 必须红且带上容器状态".format(MYSQL_SERVICE))
        alive, why = mysql_alive()
        if not alive and ("no such service" in why or "not running" in why):
            print("[PASS] A0 在 MySQL 不可达时红，并打出 ps / logs：{}".format(why[:200]))
        else:
            print("[FAIL] A0 没有按预期报出不可达：alive={} why={}".format(alive, why[:200]))
            sys.exit(1)

        print("[NEG] 负向二：语句写错（表名不存在），报错必须带语句头和 stderr")
        MYSQL_SERVICE = os.environ["MYSQL_SERVICE"] = "mysql"
        try:
            sql("SELECT 1 FROM t_order_typo LIMIT 1;")
            print("[FAIL] 坏语句居然没报错")
            sys.exit(1)
        except RuntimeError as exc:
            text = str(exc)
            if "SQL 失败" in text and "t_order_typo" in text and "stderr" in text:
                print("[PASS] 坏语句的报错带语句头与 stderr：{}".format(text[:200]))
            else:
                print("[FAIL] 报错信息不够用：{}".format(text[:200]))
                sys.exit(1)
        sys.exit(0)
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        # 第一百一十四轮踩过：异常被吞掉只剩一个"0/0 通过"，比红还难查
        traceback.print_exc()
        print("::error::verify-stock-release-stuck.py 异常退出")
        sys.exit(1)