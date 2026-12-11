#!/usr/bin/env python3
"""支付与超时关单的竞态验证。

订单在 15 分钟边缘时，两条链路会同时改它的状态：
    - OrderTimeoutCloseJob：扫到超时未付的单，先查支付状态，再 markCancelled + 回补库存；
    - PaymentSucceededListener：收到支付成功事件，markPaid。
两边都用条件更新兜底，理论上只有一个能成功。但"理论上"不算数，而且这里出问题的后果
是真金白银：用户付了钱、订单被关、库存还回补了，钱货两空。

本脚本验两个方向：

    场景 A（关单先到、支付后到）：订单超时被关并回补库存后才收到支付成功。
        期望：订单保持 CANCELLED，自动建退款单，库存不再变动。

    场景 B（支付先到、关单后到）：下单后立刻支付，同时订单已超时。
        期望：终态只能是 PAID 或 CANCELLED，且库存总额守恒——
        final == initial - 下单数 + 被关单数。等式偏大说明"付了钱还回补了库存"，
        偏小说明"关了单没回补"。

用法：
    python3 scripts/verify-pay-close-race.py
    python3 scripts/verify-pay-close-race.py --rounds 6
"""

import argparse
import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

GATEWAY = "http://127.0.0.1:8088"
CHANNEL = "mock"
SECRET = os.environ.get("PAY_CALLBACK_SECRET_MOCK", "yichen-callback-secret-mock")
TIMEOUT_MINUTES = 16  # 比配置的 15 分钟多 1，确保被判定为超时
MYSQL = ("docker", "compose", "-f", "deploy/docker-compose.yml", "exec", "-T", "mysql",
         "mysql", "-uroot", "-pyichen123456", "-N", "-B", "-e")


def http(method, url, token=None, body=None, headers=None, timeout=30):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}
    except Exception as e:  # noqa: BLE001
        return 0, {"raw": repr(e)}


def sql(statement):
    out = subprocess.run(list(MYSQL) + [statement], capture_output=True, text=True)
    return out.stdout.strip()


def stock():
    return int(sql("select available from yichen_inventory.t_inventory where product_id=1001"))


def order_status(order_no):
    return sql("select status from yichen_order.t_order where order_no='%s'" % order_no)


def refund_exists(order_no):
    return sql("select refund_no from yichen_payment.t_refund where order_no='%s'" % order_no) != ""


def sign(payment_no, trade_no, amount, status, timestamp, nonce):
    canonical = "\n".join([CHANNEL, payment_no, trade_no, "%.2f" % float(amount),
                           status, str(timestamp), nonce])
    return hmac.new(SECRET.encode(), canonical.encode(), hashlib.sha256).hexdigest()


def pay_callback(payment_no, amount, base):
    trade_no = "TRADE" + uuid.uuid4().hex[:16]
    ts = int(time.time() * 1000)
    nonce = uuid.uuid4().hex[:16]
    body = {
        "paymentNo": payment_no,
        "channelTradeNo": trade_no,
        "amount": amount,
        "status": "SUCCESS",
        "timestamp": ts,
        "nonce": nonce,
    }
    return http("POST", base + "/api/payments/callback/" + CHANNEL, body=body,
                headers={"X-Pay-Signature": sign(payment_no, trade_no, amount, "SUCCESS", ts, nonce)})


def place_order(token, base):
    status, body = http("POST", base + "/api/orders", token=token,
                        body={"items": [{"productId": 1001, "quantity": 1}]},
                        headers={"X-Idempotency-Key": "race-" + uuid.uuid4().hex[:12]})
    if status != 200:
        return None
    data = body["data"]
    return {"orderNo": data["orderNo"], "paymentNo": data["paymentNo"],
            "amount": float(data["totalAmount"])}


def make_timeout(order_no):
    sql("update yichen_order.t_order set create_time = date_sub(now(), interval %d minute) "
        "where order_no='%s'" % (TIMEOUT_MINUTES, order_no))


def wait_status(order_no, expected, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if order_status(order_no) == expected:
            return True
        time.sleep(3)
    return False


def scenario_late_payment(token, failures, base):
    print("\n场景 A：订单已超时关闭，随后收到支付成功")
    order = place_order(token, base)
    if order is None:
        failures.append("A: 下单失败，无法继续")
        return
    before = stock()
    print("  下单 %s，库存 %d" % (order["orderNo"], before))

    make_timeout(order["orderNo"])
    if not wait_status(order["orderNo"], "CANCELLED", 180):
        failures.append("A: 订单 180 秒内没被关单任务关掉，环境可能没开定时任务")
        return
    after_close = stock()
    print("  已关单，库存 %d -> %d" % (before, after_close))
    if after_close != before + 1:
        failures.append("A: 关单后库存应回补 1 件，实际 %d -> %d" % (before, after_close))

    status, body = pay_callback(order["paymentNo"], order["amount"], base)
    print("  关单后支付回调: %d" % status)
    if status != 200:
        failures.append("A: 回调未成功受理: %s %s" % (status, body))
        return

    time.sleep(12)  # 等 Kafka 消费
    final_status = order_status(order["orderNo"])
    final_stock = stock()
    print("  12 秒后：订单 %s，库存 %d" % (final_status, final_stock))

    if final_status != "CANCELLED":
        failures.append("A: 迟到支付把已关单改成了 %s（已回补的库存会对不上）" % final_status)
    if not refund_exists(order["orderNo"]):
        failures.append("A: 订单已关闭却收了钱，但没有建退款单")
    else:
        print("  已自动建退款单")
    if final_stock != after_close:
        failures.append("A: 迟到支付导致库存再次变动 %d -> %d" % (after_close, final_stock))


def scenario_concurrent(token, rounds, failures, base):
    print("\n场景 B：%d 单同时处于超时窗口，支付回调并发打入" % rounds)
    # 基线必须在下单之前取：下单本身就会扣库存，先下单再读会把已扣的量算进基线，
    # 后面「库存守恒」的等式就永远差一个下单数（这个坑第一次跑就踩了）
    initial = stock()
    orders = []
    for _ in range(rounds):
        o = place_order(token, base)
        if o:
            orders.append(o)
    if not orders:
        failures.append("B: 一单都没下成功")
        return
    print("  基线库存 %d，下单 %d 笔后 %d" % (initial, len(orders), stock()))

    for o in orders:
        make_timeout(o["orderNo"])

    results = []
    lock = threading.Lock()

    def worker(order):
        status, body = pay_callback(order["paymentNo"], order["amount"], base)
        with lock:
            results.append({"orderNo": order["orderNo"], "http": status, "body": body})

    threads = [threading.Thread(target=worker, args=(o,)) for o in orders]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    bad_cb = [r for r in results if r["http"] != 200]
    if bad_cb:
        failures.append("B: %d 个回调没被受理: %s" % (len(bad_cb), bad_cb[0]))

    # 等关单任务至少跑一轮 + Kafka 消费。
    # 这里原来是写死的 time.sleep(130)，但关单任务 60 秒一轮，多数时候 70 秒内就都到终态了，
    # 剩下 60 秒纯粹在空等。改成轮询：达标立刻返回，没达标最多等到和原来一样的时长。
    # 终态（PAID / CANCELLED）不会再变，所以轮询不会漏掉中间状态。
    deadline = time.time() + 130
    states = {}
    while True:
        states = {o["orderNo"]: order_status(o["orderNo"]) for o in orders}
        if all(v in ("PAID", "CANCELLED") for v in states.values()):
            break
        if time.time() >= deadline:
            break
        time.sleep(3)
    counts = {}
    for st in states.values():
        counts[st] = counts.get(st, 0) + 1
    final = stock()
    print("  终态分布 %s，库存 %d" % (counts, final))

    unexpected = {k: v for k, v in counts.items() if k not in ("PAID", "CANCELLED")}
    if unexpected:
        failures.append("B: 出现非终态 %s" % unexpected)

    paid = counts.get("PAID", 0)
    cancelled = counts.get("CANCELLED", 0)
    expected = initial - len(orders) + cancelled
    if final != expected:
        hint = "偏大说明付了钱还回补了库存" if final > expected else "偏小说明关了单没回补"
        failures.append("B: 库存不守恒：初始 %d - %d 单 + %d 回补 应为 %d，实际 %d（%s）"
                        % (initial, len(orders), cancelled, expected, final, hint))
    else:
        print("  库存守恒：%d - %d + %d = %d" % (initial, len(orders), cancelled, final))

    # 被关的单必须有退款，否则就是"钱收了、单关了、没退"
    missing = [no for no, st in states.items() if st == "CANCELLED" and not refund_exists(no)]
    if missing:
        failures.append("B: %d 个已关单没有退款记录: %s" % (len(missing), missing[:3]))
    elif cancelled:
        print("  %d 个已关单均有退款记录" % cancelled)

    if paid:
        print("  %d 单正常转为 PAID" % paid)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=GATEWAY)
    parser.add_argument("--rounds", type=int, default=5, help="场景 B 的订单数")
    parser.add_argument("--skip-a", action="store_true")
    parser.add_argument("--skip-b", action="store_true")
    args = parser.parse_args()

    base = args.base

    status, body = http("POST", base + "/api/auth/login",
                        body={"username": "admin", "password": "admin123"})
    if status != 200 or not (body or {}).get("data"):
        print("登录失败: %s %s" % (status, body))
        return 2
    token = body["data"]["accessToken"]

    failures = []
    if not args.skip_a:
        scenario_late_payment(token, failures, base)
    if not args.skip_b:
        scenario_concurrent(token, args.rounds, failures, base)

    print()
    if failures:
        for f in failures:
            print("[FAIL] " + f)
        return 1
    print("[PASS] 支付与关单的终态收口正确（已跑场景：%s）"
          % "/".join([x for x, skipped in (("A", args.skip_a), ("B", args.skip_b)) if not skipped]))
    return 0


if __name__ == "__main__":
    sys.exit(main())