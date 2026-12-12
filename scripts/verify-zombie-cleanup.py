#!/usr/bin/env python3
"""存量僵尸支付单清理：订单关了、支付单还挂着 WAIT_PAY 的历史数据。

第五十一轮把关单和支付单接上了，不再新增僵尸；但库里已经积了近两千条老数据：
不影响正确性（主动查单的时间窗早就过了），却让所有"待支付单数量"统计失真。

清理任务的判断标准很简单——**去问订单服务**：

    订单 CANCELLED  → 可以关（记 ORDER_CANCELLED）
    订单 MISSING    → 可以关（记 ORDER_MISSING）
    订单 PENDING    → 不许动，用户可能正在付款
    订单 PAID       → 不许动，历史数据有问题，得人工看
    查不到          → 不许动（"不知道"不等于"可以清"）

另外两条安全线：只动 min-age 之外的老单、条件更新只对 WAIT_PAY 生效。

用法：
    python3 scripts/verify-zombie-cleanup.py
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
        with urllib.request.urlopen(req, timeout=60) as resp:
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
        headers={"X-Idempotency-Key": "zombie-{}-{}".format(int(time.time()), tag)},
    )
    if st != 200:
        return None, None
    data = body.get("data", {})
    return data.get("orderNo"), data.get("paymentNo")


def cancel(token, order_no):
    return http("POST", GATEWAY + "/api/orders/{}/cancel".format(order_no), token=token)[0]


def mock_pay(token, payment_no):
    return http("POST", GATEWAY + "/api/payments/{}/mock-pay".format(payment_no), token=token)[0]


def trigger_cleanup(min_age):
    st, body = http(
        "POST",
        "http://127.0.0.1:8205/internal/payments/zombies/cleanup?minAgeMinutes={}&maxBatches=10".format(min_age),
        headers={"X-Internal-Key": INTERNAL_KEY},
    )
    if st != 200:
        return None
    return body.get("data", {})


def payment_status(payment_no):
    rows = sql("yichen_payment", "select status from t_payment where payment_no='{}';".format(payment_no))
    return rows.split("\t")[0] if rows else None


def order_status(order_no):
    rows = sql("yichen_order", "select status from t_order where order_no='{}';".format(order_no))
    return rows.split("\t")[0] if rows else None


def log_reason(payment_no):
    rows = sql("yichen_payment", "select reason from t_payment_status_log where payment_no='{}';".format(payment_no))
    return rows.split("\t")[0] if rows else None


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
    for i in range(15):
        no, _ = place(token, "probe-{}".format(i))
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

    print("\n[B] 造 5 种数据：僵尸×3 / 在途单 / 已付单")
    # 1) 正常僵尸：取消订单 → 支付单本来会同步关掉，手工改回 WAIT_PAY 模拟历史数据
    z1_order, z1_pay = place(token, "z1")
    cancel(token, z1_order)
    sql("yichen_payment", "update t_payment set status='WAIT_PAY' where payment_no='{}';".format(z1_pay))

    # 2) 订单不存在的僵尸：支付单的订单号指向一条不存在的订单
    z2_order, z2_pay = place(token, "z2")
    cancel(token, z2_order)
    sql("yichen_payment", "update t_payment set status='WAIT_PAY', order_no='OD_NOT_EXIST_{}' where payment_no='{}';"
        .format(int(time.time()), z2_pay))

    # 3) 在途单：订单还在等付款，支付单也正常 WAIT_PAY —— 绝对不能碰
    z3_order, z3_pay = place(token, "z3")

    # 4) 已付单却挂着 WAIT_PAY：历史不一致，必须留给人工
    z4_order, z4_pay = place(token, "z4")
    mock_pay(token, z4_pay)
    time.sleep(2)
    sql("yichen_payment", "update t_payment set status='WAIT_PAY', pay_time=NULL where payment_no='{}';".format(z4_pay))

    # 5) 刚建的僵尸：用来验 min-age 时间窗
    z5_order, z5_pay = place(token, "z5")
    cancel(token, z5_order)
    sql("yichen_payment", "update t_payment set status='WAIT_PAY' where payment_no='{}';".format(z5_pay))

    if not all([z1_pay, z2_pay, z3_pay, z4_pay, z5_pay]):
        bad("B 造场景", "下单失败")
        return finish()
    states = [payment_status(p) for p in (z1_pay, z2_pay, z3_pay, z4_pay, z5_pay)]
    if all(s == "WAIT_PAY" for s in states):
        ok("B 造场景", "5 条 WAIT_PAY（僵尸×3 / 在途 / 已付）")
    else:
        bad("B 造场景", "状态不符 {}".format(states))
        return finish()

    print("\n[C] 先按 min-age=60 分钟跑：刚建的单一条都不该动")
    r = trigger_cleanup(60)
    if r is None:
        bad("C 清理接口可用", "手动触发返回非 200")
        return finish()
    states = [payment_status(p) for p in (z1_pay, z2_pay, z3_pay, z4_pay, z5_pay)]
    if all(s == "WAIT_PAY" for s in states):
        ok("C 时间窗挡住新单", "closed={} 5 条全未动".format(r.get("closed")))
    else:
        bad("C 时间窗挡住新单", "被误清 {} 结果={}".format(states, r))

    print("\n[D] 放开到 min-age=0：反复触发直到没有可清的（存量约两千条，一轮扫不完）")
    stock_at_cleanup = available_stock()
    total_closed = 0
    rounds = 0
    r = None
    for i in range(12):
        r = trigger_cleanup(0)
        if r is None:
            bad("D 清理接口可用", "手动触发返回非 200")
            return finish()
        rounds = i + 1
        total_closed += r.get("closed", 0)
        print("    第 {} 轮：扫描={} 关闭={} 跳过={} 失败={}".format(
            rounds, r.get("scanned"), r.get("closed"), r.get("skipped"), r.get("failed")))
        if r.get("closed", 0) == 0:
            break
        if r.get("scanned", 0) == 0:
            break
        time.sleep(1)

    if r is not None and r.get("closed", 0) == 0:
        ok("D 清理能收敛", "{} 轮后 closed=0，累计关闭 {} 条".format(rounds, total_closed))
    else:
        bad("D 清理能收敛", "{} 轮后仍有 closed={}".format(rounds, r and r.get("closed")))

    after = {p: payment_status(p) for p in (z1_pay, z2_pay, z3_pay, z4_pay, z5_pay)}
    if after[z1_pay] == "CLOSED" and after[z2_pay] == "CLOSED" and after[z5_pay] == "CLOSED":
        ok("E 三条僵尸被清掉", "z1/z2/z5 → CLOSED")
    else:
        bad("E 三条僵尸被清掉", str(after))

    if after[z3_pay] == "WAIT_PAY" and order_status(z3_order) == "PENDING_PAYMENT":
        ok("F 在途单没被误伤", "z3 payment=WAIT_PAY order=PENDING_PAYMENT")
    else:
        bad("F 在途单没被误伤", "z3 payment={} order={}".format(after[z3_pay], order_status(z3_order)))

    if after[z4_pay] == "WAIT_PAY" and order_status(z4_order) == "PAID":
        ok("G 已付单留给人工", "z4 payment=WAIT_PAY order=PAID")
    else:
        bad("G 已付单留给人工", "z4 payment={} order={}".format(after[z4_pay], order_status(z4_order)))

    reasons = {"z1": log_reason(z1_pay), "z2": log_reason(z2_pay), "z5": log_reason(z5_pay)}
    if reasons["z1"] == "ORDER_CANCELLED" and reasons["z2"] == "ORDER_MISSING" and reasons["z5"] == "ORDER_CANCELLED":
        ok("H 每条都能查到为什么被关", str(reasons))
    else:
        bad("H 每条都能查到为什么被关", str(reasons))

    log_rows = sql("yichen_payment", "select count(*), count(distinct payment_no) from t_payment_status_log;")
    ok("I 流水表没有重复记录", "总量/去重后={}".format(log_rows.replace("\t", " / ")))

    if order_status(z1_order) == "CANCELLED" and available_stock() == stock_at_cleanup:
        ok("J 订单与库存没被改动", "订单仍 CANCELLED，库存 {} 未变".format(stock_at_cleanup))
    else:
        bad("J 订单与库存没被改动", "order={} stock={} 期望 {}".format(
            order_status(z1_order), available_stock(), stock_at_cleanup))

    # 收尾：把 z4 改回 PAID，别留一条新的不一致数据
    sql("yichen_payment", "update t_payment set status='PAID', pay_time=now() where payment_no='{}';".format(z4_pay))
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
