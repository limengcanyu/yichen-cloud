#!/usr/bin/env python3
"""库存对账：孤儿流水必须能被清掉，真实订单的库存一把都不能加回去。

孤儿从哪来：order 侧 Feign 5 秒放弃并回滚，inventory 侧的扣减在行锁释放后仍然提交。
第四十八轮把 innodb_lock_wait_timeout 压到 3 秒，把窗口收窄了，但收窄不等于没有。
这个脚本验证兜底任务真的能兜住，而且不会误伤。

用法：python3 scripts/verify-reconcile.py
前置：全栈已起（deploy/docker-compose.yml）
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

INVENTORY = os.environ.get("INVENTORY_BASE", "http://127.0.0.1:8203")
GATEWAY = os.environ.get("GATEWAY_BASE", "http://127.0.0.1:8088")
INTERNAL_KEY = "yichen-internal-dev-key"
PRODUCT_ID = 1001
COMPOSE = ["docker", "compose", "-f", "deploy/docker-compose.yml"] if os.path.isdir("deploy") else ["docker", "compose"]

passed = 0
failed = 0


def check(name, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1
        print(f"  \033[32m✓\033[0m {name}")
    else:
        failed += 1
        print(f"  \033[31m✗\033[0m {name}  {detail}")
        print(f"::error::{name} {detail}")


def sql(query):
    """返回结果行（去掉了列名），每行是 tab 分隔的字符串列表"""
    cmd = COMPOSE + [
        "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456",
        "-N", "-B", "-e", query,
    ]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if out.returncode != 0:
        raise RuntimeError(f"mysql 失败: {out.stderr[:500]}")
    return [line.split("\t") for line in out.stdout.strip().split("\n") if line.strip()]


def scalar(query, default=0):
    rows = sql(query)
    if not rows or not rows[0] or rows[0][0] in ("", "NULL"):
        return default
    return int(rows[0][0])


def redis(*args):
    subprocess.run(COMPOSE + ["exec", "-T", "redis", "redis-cli", *args],
                   capture_output=True, text=True, timeout=30)


def stock():
    return scalar(
        f"select available from yichen_inventory.t_inventory where product_id={PRODUCT_ID}"
    )


def reconcile_rows():
    return scalar("select count(*) from yichen_inventory.t_inventory_log where type='RECONCILE'")


def real_orphan():
    """真正的孤儿：有 DEDUCT、订单不存在、且还没被回补过"""
    return scalar(
        "select count(*) from yichen_inventory.t_inventory_log l "
        "left join yichen_order.t_order o on l.order_no = o.order_no "
        "where l.type='DEDUCT' and o.id is null "
        "and not exists (select 1 from yichen_inventory.t_inventory_log r "
        "where r.order_no=l.order_no and r.product_id=l.product_id and r.type='RECONCILE')"
    )


def trigger():
    req = urllib.request.Request(
        f"{INVENTORY}/internal/inventory/reconcile",
        method="POST",
        headers={"X-Internal-Key": INTERNAL_KEY},
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        return json.loads(resp.read().decode())["data"]


def insert_flow(order_no, quantity, minutes_ago):
    """直接写一条 DEDUCT 流水，绕开接口——模拟"扣减提交了但订单没落库"的残留"""
    next_id = scalar("select coalesce(max(id),0)+1 from yichen_inventory.t_inventory_log")
    sql(
        "insert into yichen_inventory.t_inventory_log "
        "(id, order_no, product_id, quantity, type, create_time) values "
        f"({next_id}, '{order_no}', {PRODUCT_ID}, {quantity}, 'DEDUCT', "
        f"now() - interval {minutes_ago} minute)"
    )
    return next_id


def delete_flow(order_no):
    sql(f"delete from yichen_inventory.t_inventory_log where order_no='{order_no}'")


def main():
    ts = int(time.time())
    orphan_no = f"ORPHAN{ts}"
    live_no = f"LIVE{ts}"
    cleanup = []

    print("=== 库存对账（孤儿清理） ===")

    # A. 就绪
    print("\n[A] 服务就绪")
    for _ in range(30):
        try:
            with urllib.request.urlopen(f"{INVENTORY}/actuator/health", timeout=5) as r:
                if r.status == 200:
                    break
        except Exception:
            pass
        time.sleep(2)
    else:
        check("inventory 就绪", False, "45 秒内 /actuator/health 没起来")
        return 1
    check("inventory 就绪", True)

    stock0 = stock()
    recon0 = reconcile_rows()
    orphan0 = real_orphan()
    print(f"  基线 stock={stock0} reconcile={recon0} real_orphan={orphan0}")

    # B. 造一条真孤儿：流水有、订单没有
    print("\n[B] 造一条孤儿流水")
    insert_flow(orphan_no, 1, 10)
    cleanup.append(orphan_no)
    redis("del", "yichen:inventory:reconcile:cursor")
    check("孤儿流水已落库", real_orphan() == orphan0 + 1,
          f"real_orphan 期望 {orphan0 + 1}，实际 {real_orphan()}")

    # C. 对账清掉它
    print("\n[C] 触发对账")
    result = trigger()
    print(f"  {result}")
    check("本轮至少回补一条", result["reconciled"] >= 1, str(result))
    check("孤儿清零", real_orphan() == 0, f"还残留 {real_orphan()} 条")
    check("库存回补到位", stock() == stock0 + 1, f"期望 {stock0 + 1}，实际 {stock()}")
    check("生成了 RECONCILE 流水", reconcile_rows() == recon0 + 1,
          f"期望 {recon0 + 1}，实际 {reconcile_rows()}")

    # D. 幂等：再跑一次不能多加
    print("\n[D] 重复触发（幂等）")
    stock_a = stock()
    recon_a = reconcile_rows()
    result = trigger()
    print(f"  {result}")
    check("重复触发不再回补", stock() == stock_a and reconcile_rows() == recon_a,
          f"stock {stock_a}->{stock()} reconcile {recon_a}->{reconcile_rows()}")
    check("水位生效，第二轮不重扫", result["scanned"] == 0, f"scanned={result['scanned']}")

    # E. 订单真的存在时，绝不能回补
    print("\n[E] 订单存在时不回补（安全线）")
    order_no = None
    token = None
    try:
        login_body = json.dumps({"username": "admin", "password": "admin123"}).encode()
        req = urllib.request.Request(
            f"{GATEWAY}/api/auth/login", data=login_body, method="POST",
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            token = json.loads(resp.read().decode())["data"]["accessToken"]

        body = json.dumps({"items": [{"productId": PRODUCT_ID, "quantity": 1}]}).encode()
        req = urllib.request.Request(
            f"{GATEWAY}/api/orders",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + token,
                "X-Idempotency-Key": f"reconcile-check-{ts}",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            order_no = json.loads(resp.read().decode())["data"]["orderNo"]
    except Exception as exc:
        print(f"  下单失败（跳过 E）：{exc}")

    if order_no:
        cleanup.append(order_no)
        # 这笔订单的 DEDUCT 流水会被对账扫到，此时订单确实存在，必须原样放过。
        # 唯一索引 uk_order_product_type 保证同订单同商品同类型只有一条流水，
        # 所以这里不需要再插重复记录，直接把水位清零重扫一遍就是最真实的场景。
        # 这单的 DEDUCT 流水是刚刚写的，落在 5 分钟安全窗外，对账本来就不该扫它。
        # 把 create_time 往前挪到 10 分钟前，才能真的验"订单存在 → 不回补"这条线。
        # （CI 是全新库，没有历史流水，不挪的话 scanned 会是 0，断言永远过不了。）
        sql(
            "update yichen_inventory.t_inventory_log "
            f"set create_time = now() - interval 10 minute "
            f"where order_no='{order_no}' and product_id={PRODUCT_ID} and type='DEDUCT'"
        )
        stock_b = stock()
        redis("del", "yichen:inventory:reconcile:cursor")
        result = trigger()
        print(f"  {result}")
        check("真实订单的流水不被回补", stock() == stock_b,
              f"stock {stock_b}->{stock()}，说明把真有订单的库存加回去了")
        check("真实订单不产生 RECONCILE", reconcile_rows() == recon_a,
              f"RECONCILE 多出 {reconcile_rows() - recon_a} 条")
        check("扫码量覆盖到这笔订单", result["scanned"] > 0, str(result))
    else:
        check("订单存在时不回补", False, "下单失败，E 段无法验证")

    # 收尾
    print("\n[F] 清理")
    if order_no:
        try:
            req = urllib.request.Request(
                f"{GATEWAY}/api/orders/{order_no}/cancel", method="POST",
                headers={"Authorization": "Bearer " + (token or "")})
            urllib.request.urlopen(req, timeout=30).read()
        except Exception as exc:
            print(f"  取消订单 {order_no} 失败：{exc}")
    for no in cleanup:
        try:
            delete_flow(no)
        except Exception as exc:
            print(f"  清理 {no} 失败：{exc}")
    redis("del", "yichen:inventory:reconcile:cursor")
    print(f"  清理后 real_orphan={real_orphan()}")

    print(f"\n=== 结果：{passed} 通过 / {failed} 失败 ===")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    # CI 里步骤日志要 admin 才能下载（403），annotations 只收 ::error::。
    # 所以任何未捕获异常都必须自己转成 ::error::，否则红了等于没说话。
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        import traceback

        tb = traceback.format_exc()
        print(tb)
        print("::error::对账脚本异常 " + " | ".join(tb.strip().splitlines()[-6:])[:900])
        sys.exit(1)