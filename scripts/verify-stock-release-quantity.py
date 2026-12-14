#!/usr/bin/env python3
"""库存回补不许"假装成功"：数量以扣减流水为准，跳过要能看见，下游挂了要真失败。

第六十五到六十八轮把"毒单能不能被看见、能不能被重开"补齐了，但回补本身有两处会静默成功：

1. `rollback` 按**调用方传来的数量**加库存。订单明细和历史扣减流水对不上时（明细被改过、
   早期数据按别的数量扣的），就会凭空多还几件——回补越多，超卖风险越大。
2. Feign 降级工厂原来对 `rollback` 返回 `Result.ok()`。库存服务整个挂掉时，订单侧看到 200，
   直接 `stock_released=1`，而一件库存都没加回去，补偿任务再也不会捞到这笔单。

脚本用三条互不干扰的商品（1111 / 1112 / 1113）走一遍：

    A 造数：订单 OD-QN-1 明细 1111×5、1112×3，但只给 1111 造 DEDUCT 流水（数量 2）
    B 基线
    C 跑一轮回补 → 订单被标记已回补
    D 1111 只加回 2（按流水），不是明细的 5
    E 1112 一件没加（没有扣减流水，跳过才是对的）
    F 停掉库存服务 → 另一笔单回补必须失败、attempts+1、不标记已回补
    G 起回服务 → 再跑一轮，补成功
    H 清理

用法:
    python3 scripts/verify-stock-release-quantity.py
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

ORDER = os.environ.get("ORDER_URL", "http://127.0.0.1:8204")
INVENTORY = os.environ.get("INVENTORY_URL", "http://127.0.0.1:8203")
INTERNAL_KEY = os.environ.get("INTERNAL_KEY", "yichen-internal-dev-key")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()

ORDER_SCHEMA = "yichen_order"
INVENTORY_SCHEMA = "yichen_inventory"
PREFIX = "OD-QN-"
BASE_ID = 9110000000000000000
PRODUCT_A = 1111  # 明细 5 件，流水只有 2 件
PRODUCT_B = 1112  # 明细有，流水没有
PRODUCT_C = 1113  # 只用于"库存服务挂了"那一笔
ORDER_NO = PREFIX + "1"
ORDER_NO_DOWN = PREFIX + "2"

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    # CI 的日志匿名拉不到，annotation 是唯一能读到的失败细节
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
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as ex:
        try:
            return ex.code, json.loads(ex.read().decode())
        except Exception:  # noqa: BLE001
            return ex.code, {}
    except Exception as ex:  # noqa: BLE001  连接被拒/超时也要给出可读结果，不能让脚本崩掉
        return 0, {"message": "调用失败: {}".format(ex)}


def retry_once():
    st, body = internal("POST", "/internal/orders/stock-release/retry?maxAttempts=5&limit=200")
    if st != 200:
        raise RuntimeError("retry 接口 status={} body={}".format(st, body))
    return body.get("data") or {}


def order_state(order_no):
    out = sql(
        "SELECT status, stock_released, release_attempts FROM t_order WHERE order_no = '{}';".format(order_no)
    )
    if not out:
        return None
    parts = out.split("\t")
    return {"status": parts[0], "released": int(parts[1]), "attempts": int(parts[2])}


def available(product_id):
    out = sql(
        "SELECT available FROM t_inventory WHERE product_id = {};".format(product_id), INVENTORY_SCHEMA
    )
    return int(out) if out else None


def compose(*args, timeout=240):
    r = subprocess.run([*COMPOSE, *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError("docker compose {} 失败: {}".format(" ".join(args), r.stderr.strip()[-500:]))


def wait_healthy(service, seconds=240):
    for _ in range(seconds // 5):
        r = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Health.Status}}", "yichen-cloud-{}-1".format(service)],
            capture_output=True,
            text=True,
        )
        if r.stdout.strip() == "healthy":
            return True
        time.sleep(5)
    ps = subprocess.run(
        ["docker", "ps", "-a", "--filter", "name={}".format(service), "--format", "{{.Names}} {{.Status}}"],
        capture_output=True,
        text=True,
    )
    print("    等 healthy 超时，容器状态: {}".format(ps.stdout.strip() or "（没有容器）"))
    return False


def probe_inventory(timeout=3):
    """库存服务在宿主上的探活：连不上 = 真的不可达。"""
    try:
        with urllib.request.urlopen(INVENTORY + "/actuator/health", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001  拒连、超时、5xx 都算不可达
        return False


def wait_container_down(service, seconds=90):
    """停容器后不能只 sleep 3 秒：compose stop 返回时进程可能还在收尾、Nacos 也还没摘除。
    等到容器不是 running、且端口探活失败，再去做"下游挂了"的断言。"""
    deadline = time.time() + seconds
    while time.time() < deadline:
        r = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Status}}", "yichen-cloud-{}-1".format(service)],
            capture_output=True,
            text=True,
        )
        status = r.stdout.strip()
        if status != "running" and not probe_inventory():
            print("    容器状态={}，探活已失败".format(status))
            return True
        time.sleep(3)
    print("    {} 没有停干净（状态={} 探活={}）".format(service, status, probe_inventory()))
    return False


def cleanup():
    sql("DELETE FROM t_order_item WHERE order_no LIKE '{}%';".format(PREFIX))
    sql("DELETE FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX))
    sql(
        "DELETE FROM t_inventory_log WHERE order_no LIKE '{}%';".format(PREFIX), INVENTORY_SCHEMA
    )
    sql(
        "DELETE FROM t_inventory WHERE product_id IN ({}, {}, {});".format(PRODUCT_A, PRODUCT_B, PRODUCT_C),
        INVENTORY_SCHEMA,
    )


def seed():
    cleanup()
    for product_id, qty in ((PRODUCT_A, 100), (PRODUCT_B, 50), (PRODUCT_C, 10)):
        sql(
            "INSERT INTO t_inventory (id, product_id, available, locked, deleted, version)"
            " VALUES ({}, {}, {}, 0, 0, 0);".format(BASE_ID + product_id, product_id, qty),
            INVENTORY_SCHEMA,
        )
    sql(
        "INSERT INTO t_order (id, order_no, user_id, total_amount, status, payment_no,"
        " stock_released, release_attempts, create_time, update_time, deleted, version) VALUES"
        " ({0}, '{1}', 2, 9.90, 'CANCELLED', NULL, 0, 0, NOW() - INTERVAL 30 MINUTE, NOW(), 0, 0);".format(
            BASE_ID + 1, ORDER_NO
        )
    )
    # 明细：A 5 件、B 3 件
    items = [
        (ORDER_NO, PRODUCT_A, 5),
        (ORDER_NO, PRODUCT_B, 3),
    ]
    for index, (order_no, product_id, qty) in enumerate(items, start=1):
        sql(
            "INSERT INTO t_order_item (id, order_no, product_id, product_name, price, quantity,"
            " create_time, update_time, deleted, version) VALUES"
            " ({0}, '{1}', {2}, '回补数量测试', 9.90, {3}, NOW(), NOW(), 0, 0);".format(
                BASE_ID + 1_000_000_000 + index, order_no, product_id, qty
            )
        )
    # 只给 A 造扣减流水，且数量只记了 2 件（模拟明细与流水对不上）；B 完全没有流水
    sql(
        "INSERT INTO t_inventory_log (id, order_no, product_id, quantity, type, deleted, version) VALUES"
        " ({}, '{}', {}, 2, 'DEDUCT', 0, 0);".format(BASE_ID + 9_000_000_001, ORDER_NO, PRODUCT_A),
        INVENTORY_SCHEMA,
    )


def seed_down_order():
    """第二单只在"库存服务挂掉"那一步之前造，否则会被 C 那轮一起补掉"""
    sql(
        "INSERT INTO t_order (id, order_no, user_id, total_amount, status, payment_no,"
        " stock_released, release_attempts, create_time, update_time, deleted, version) VALUES"
        " ({0}, '{1}', 2, 9.90, 'CANCELLED', NULL, 0, 0, NOW() - INTERVAL 30 MINUTE, NOW(), 0, 0);".format(
            BASE_ID + 2, ORDER_NO_DOWN
        )
    )
    sql(
        "INSERT INTO t_order_item (id, order_no, product_id, product_name, price, quantity,"
        " create_time, update_time, deleted, version) VALUES"
        " ({0}, '{1}', {2}, '回补数量测试', 9.90, 1, NOW(), NOW(), 0, 0);".format(
            BASE_ID + 1_000_000_009, ORDER_NO_DOWN, PRODUCT_C
        )
    )


def main():
    print("[A] 造数：明细 1111×5 / 1112×3，扣减流水只有 1111×2")
    seed()
    current = order_state(ORDER_NO)
    if current and current["status"] == "CANCELLED" and current["released"] == 0:
        ok("A 造数", current)
    else:
        bad("A 造数", "实际 {}".format(current))
        return finish()

    print("\n[B] 基线库存：1111=100 / 1112=50")
    a0, b0 = available(PRODUCT_A), available(PRODUCT_B)
    print("    实际 1111={} 1112={}".format(a0, b0))
    if a0 == 100 and b0 == 50:
        ok("B 基线", "1111=100 1112=50")
    else:
        bad("B 基线", "1111={} 1112={}".format(a0, b0))
        return finish()

    print("\n[C] 跑一轮回补：订单被标记已回补")
    summary = retry_once()
    current = order_state(ORDER_NO)
    print("    retry 返回 {}，订单 {}".format(summary, current))
    # 只看目标订单：库里有别的待回补单时 scanned 会更大，那不是这条断言要管的事
    if summary.get("scanned", 0) >= 1 and current and current["released"] == 1:
        ok("C 订单已标记回补", "stock_released=1")
    else:
        bad("C 订单已标记回补", "{}".format(current))

    print("\n[D] 1111 只加回 2 件（按扣减流水），不是明细里的 5 件")
    a1 = available(PRODUCT_A)
    print("    1111 现在 {}".format(a1))
    if a1 == 102:
        ok("D 按流水数量回补", "100 → 102（不是 105）")
    else:
        bad("D 按流水数量回补", "1111={}，期望 102".format(a1))

    print("\n[E] 1112 一件没加：没有扣减流水，说明当时没扣过")
    b1 = available(PRODUCT_B)
    print("    1112 现在 {}".format(b1))
    if b1 == 50:
        ok("E 无流水不凭空加", "仍是 50")
    else:
        bad("E 无流水不凭空加", "1112={}，期望 50".format(b1))

    print("\n[F] 停掉库存服务：回补必须真失败，不能假装成功")
    compose("stop", "inventory-service")
    # 先停干净（容器非 running + 端口探活失败）再造数：造数在停服务之后，时序上就没有
    # "单造好了但服务还能连上"的窗口——CI 上第一次红就是这里，compose stop 返回不等于进程已退出
    if not wait_container_down("inventory-service"):
        bad("F 库存服务停干净", "90 秒内容器仍在 running 或端口仍可连")
        compose("start", "inventory-service")
        wait_healthy("inventory-service")
        return finish()
    seed_down_order()
    started = False
    try:
        summary = retry_once()
        current = order_state(ORDER_NO_DOWN)
        print("    retry 返回 {}，订单 {}".format(summary, current))
        if current and current["released"] == 0 and current["attempts"] >= 1:
            ok("F 下游挂了不标记回补", "stock_released=0 attempts={}".format(current["attempts"]))
        else:
            bad("F 下游挂了不标记回补", "{}".format(current))
    finally:
        compose("start", "inventory-service")
        started = wait_healthy("inventory-service")
    if not started:
        bad("F 恢复库存服务", "240 秒内没健康")
        return finish()

    print("\n[G] 库存服务恢复后，再跑一轮补成功")
    # Nacos 注册/摘除有延迟，启动后先给几秒让 order 侧重新看到实例
    time.sleep(5)
    final = None
    for attempt in range(1, 11):
        summary = retry_once()
        final = order_state(ORDER_NO_DOWN)
        print("    第 {} 轮 retry={} 订单={}".format(attempt, summary, final))
        if final and final["released"] == 1:
            break
        # 每次失败都会累加 attempts，别把测试单自己推成毒单
        sql(
            "UPDATE t_order SET release_attempts = 0 WHERE order_no = '{}' AND stock_released = 0;".format(
                ORDER_NO_DOWN
            )
        )
        time.sleep(6)
    print("    订单 {}".format(final))
    if final and final["released"] == 1:
        ok("G 恢复后补成功", "stock_released=1")
    else:
        bad("G 恢复后补成功", "{}".format(final))

    return finish()


def finish():
    try:
        cleanup()
    except Exception as exc:  # noqa: BLE001
        print("清理失败（不影响结论）: {}".format(exc))
    left_order = sql("SELECT COUNT(*) FROM t_order WHERE order_no LIKE '{}%';".format(PREFIX))
    left_log = sql(
        "SELECT COUNT(*) FROM t_inventory_log WHERE order_no LIKE '{}%';".format(PREFIX), INVENTORY_SCHEMA
    )
    left_inv = sql(
        "SELECT COUNT(*) FROM t_inventory WHERE product_id IN ({}, {}, {});".format(
            PRODUCT_A, PRODUCT_B, PRODUCT_C
        ),
        INVENTORY_SCHEMA,
    )
    if left_order == "0" and left_log == "0" and left_inv == "0":
        ok("H 测试数据已清理", "订单 / 流水 / 库存都无残留")
    else:
        bad("H 测试数据已清理", "order={} log={} inventory={}".format(left_order, left_log, left_inv))

    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())