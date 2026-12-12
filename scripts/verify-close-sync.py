#!/usr/bin/env python3
"""关单前关闭支付单：别再造"订单已取消、支付单还 WAIT_PAY"的僵尸单。

上一轮把主动查单改成倒序 + 时间窗，只是把僵尸单挡在查询窗口外——钱能补回来，但库里
那批"订单 CANCELLED、支付单 WAIT_PAY"的记录一条没少，它们本来就不该被创建。

根源是关单只改订单表、不碰支付表。这轮补上：
  * 超时关单：先问渠道，没收到钱就把支付单置 CLOSED，然后才关订单；
  * 关单前查渠道发现已收款：不关单，改补付（钱收了不能关单）；
  * 用户主动取消：取消后顺手关支付单。

用法：
    python3 scripts/verify-close-sync.py

约需 130 秒（要等一轮关单任务）。
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8088")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()
PRODUCT_ID = 1001
INTERNAL_KEY = "yichen-internal-dev-key"
START_STOCK = 60

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    # CI 上只看得到 ::error:: 注解，光 print 等于没留痕迹
    print("::error::{} — {}".format(name, detail))


def sql(schema, statement):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", schema, "-e", statement],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def http(method, url, token=None, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except Exception:  # noqa: BLE001
        return 0, {}


def login():
    st, body = http("POST", GATEWAY + "/api/auth/login", body={"username": "admin", "password": "admin123"})
    if st != 200:
        print("登录失败 status={}".format(st))
        sys.exit(1)
    return body["data"]["accessToken"]


def place(token, tag):
    st, body = http(
        "POST",
        GATEWAY + "/api/orders",
        token=token,
        body={"items": [{"productId": PRODUCT_ID, "quantity": 1}]},
        headers={"X-Idempotency-Key": "close-sync-{}-{}".format(int(time.time()), tag)},
    )
    if st != 200:
        return None, None
    data = body.get("data", {})
    return data.get("orderNo"), data.get("paymentNo"), str(data.get("totalAmount"))


def cancel(token, order_no):
    return http("POST", GATEWAY + "/api/orders/{}/cancel".format(order_no), token=token)[0]


def confirm_paid(payment_no, amount="399.0"):
    return http(
        "POST",
        "http://127.0.0.1:8205/internal/mock-channel/trades/{}?amount={}".format(payment_no, amount),
        headers={"X-Internal-Key": INTERNAL_KEY},
    )[0]


def order_status(order_no):
    rows = sql("yichen_order", "select status from t_order where order_no='{}';".format(order_no))
    return rows.split("\t")[0] if rows else None


def payment_status(order_no):
    rows = sql(
        "yichen_payment",
        "select status from t_payment where order_no='{}' order by id desc limit 1;".format(order_no),
    )
    return rows.split("\t")[0] if rows else None


def refund_count(order_no):
    rows = sql("yichen_payment", "select count(*) from t_refund where order_no='{}';".format(order_no))
    return int(rows) if rows else 0


def zombie_count():
    """订单已取消、支付单还挂着 WAIT_PAY —— 每个都是主动查单队列里的死重"""
    rows = sql(
        "yichen_payment",
        "select count(*) from yichen_payment.t_payment p"
        " join yichen_order.t_order o on p.order_no = o.order_no"
        " where p.status = 'WAIT_PAY' and o.status = 'CANCELLED';",
    )
    return int(rows) if rows else 0


def available_stock():
    rows = sql("yichen_inventory", "select available from t_inventory where product_id = {};".format(PRODUCT_ID))
    return int(rows) if rows else -1


def reset_stock():
    sql("yichen_inventory", "update t_inventory set available = {} where product_id = {};".format(START_STOCK, PRODUCT_ID))
    subprocess.run(
        [*COMPOSE, "exec", "-T", "redis", "redis-cli", "DEL", "yichen:inventory:{}".format(PRODUCT_ID)],
        capture_output=True,
        timeout=60,
    )


def wait_ready(token):
    """payment 刚重建时网关健康、但 order 侧 Feign 熔断还没恢复，造场景会直接 503。
    用一张探针单把 order → payment 整条链路走通，再开始。"""
    for i in range(15):
        no, _, _ = place(token, "probe-{}".format(i))
        if no and order_status(no) == "PENDING_PAYMENT":
            cancel(token, no)
            return True
        time.sleep(6)
    return False


def main():
    token = login()
    if not wait_ready(token):
        bad("A 下单链路就绪", "90 秒内 order→payment 没打通")
        return finish()
    ok("A 下单链路就绪")

    reset_stock()
    zombies_before = zombie_count()
    stock_before = available_stock()

    # 两个场景一起造，只等一轮关单任务（每等多一轮就是 60 秒）
    no_timeout, _, _ = place(token, "timeout")                          # 真没付款
    no_late_pay, pay_late_pay, amount = place(token, "late-pay")        # 渠道收了钱，回调没来
    no_cancel, _, _ = place(token, "cancel")                            # 用户主动取消
    if not all([no_timeout, no_late_pay, no_cancel]):
        bad("B 造单", "下单失败 {}".format([no_timeout, no_late_pay, no_cancel]))
        return finish()
    ok("B 造单", "超时未付 / 超时已付 / 主动取消 各 1 单")

    confirm_paid(pay_late_pay, amount)

    # 挪到 16 分钟前，越过默认 15 分钟阈值；支付单时间不动，让主动查单扫不到，
    # 确保推进它的是关单任务自己
    sql(
        "yichen_order",
        "update t_order set create_time = now() - interval 16 minute where order_no in ('{}','{}');".format(
            no_timeout, no_late_pay
        ),
    )

    # 场景 3 立刻可验：取消后支付单应该同时被关掉
    st = cancel(token, no_cancel)
    if st == 200 and order_status(no_cancel) == "CANCELLED":
        ps = payment_status(no_cancel)
        if ps == "CLOSED":
            ok("C 主动取消后支付单同步关闭", "order=CANCELLED payment=CLOSED")
        else:
            bad("C 主动取消后支付单同步关闭", "payment={}，僵尸单又加一条".format(ps))
    else:
        bad("C 主动取消后支付单同步关闭", "取消失败 status={}".format(st))

    print("等关单任务处理（最多 120 秒）…")
    deadline = time.time() + 120
    while time.time() < deadline:
        if order_status(no_timeout) == "CANCELLED" and order_status(no_late_pay) == "PAID":
            break
        time.sleep(5)

    # 场景 1：没付钱 → 关单 + 关支付单
    st = order_status(no_timeout)
    ps = payment_status(no_timeout)
    if st == "CANCELLED" and ps == "CLOSED":
        ok("D 超时未付：关单同时关支付单", "order=CANCELLED payment=CLOSED")
    else:
        bad("D 超时未付：关单同时关支付单", "order={} payment={}".format(st, ps))

    # 场景 2：渠道已经收了钱 → 不许关单，必须补成已支付
    st = order_status(no_late_pay)
    ps = payment_status(no_late_pay)
    if st == "PAID" and ps == "PAID" and refund_count(no_late_pay) == 0:
        ok("E 超时但渠道已收款：改为补付，不关单", "order=PAID payment=PAID 无退款单")
    else:
        bad(
            "E 超时但渠道已收款：改为补付，不关单",
            "order={} payment={} 退款单={}".format(st, ps, refund_count(no_late_pay)),
        )

    # 僵尸单不许再增长：这一轮的三个单，没有一个该留下 WAIT_PAY
    zombies_after = zombie_count()
    if zombies_after == zombies_before:
        ok("F 没有新增僵尸支付单", "{} → {}".format(zombies_before, zombies_after))
    else:
        bad("F 没有新增僵尸支付单", "{} → {}，多了 {} 条".format(
            zombies_before, zombies_after, zombies_after - zombies_before))

    # 库存：两单超时的，一单回补（净 0）、一单已付（净 -1）、主动取消的一单回补（净 0）
    time.sleep(3)
    stock_after = available_stock()
    expected = stock_before - 1
    if stock_after == expected:
        ok("G 库存与订单状态对得上", "{} → {}（已付那单扣减）".format(stock_before, stock_after))
    else:
        bad("G 库存与订单状态对得上", "{} → {} 期望 {}".format(stock_before, stock_after, expected))

    reset_stock()
    print("库存已恢复为 {}".format(START_STOCK))
    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print("::error::脚本异常: {}".format(exc))
        raise
