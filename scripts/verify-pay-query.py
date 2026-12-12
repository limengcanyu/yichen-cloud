#!/usr/bin/env python3
"""主动查单：回调会丢，查单不会。

支付回调是"对方来告诉你"，网络抖一下、对方重试几次放弃，这条消息就没了。
钱在渠道那边已经收了，我们的订单却还是待支付——15 分钟后被超时关单、库存回补，
用户付的钱就这么没了。所以必须有"我去问渠道"的兜底。

这个脚本验四件事：
  1. 回调丢失时，主动查单能把订单补成已支付，且库存不回补
  2. 补单不能重复发事件（幂等）
  3. 订单已被取消、渠道却收了钱时，必须自动退款
  4. 超过 max-age-minutes 的单不再查（否则历史僵尸永远占着队伍头部）

用法：python3 scripts/verify-pay-query.py
前置：全栈已起（deploy/docker-compose.yml）
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8088")
PAYMENT = os.environ.get("PAYMENT_BASE", "http://127.0.0.1:8205")
INTERNAL_KEY = "yichen-internal-dev-key"
PRODUCT_ID = 1001
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()

# 主动查单 60 秒一轮，造完场景等一轮多一点
WAIT_SECONDS = int(os.environ.get("WAIT_SECONDS", "75"))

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
    out = subprocess.run(
        COMPOSE + ["exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", "-e", query],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if out.returncode != 0:
        raise RuntimeError(f"mysql 失败: {out.stderr[:400]}")
    return out.stdout.strip()


def scalar(query, default=""):
    rows = [r for r in sql(query).split("\n") if r.strip()]
    return rows[0].split("\t")[0] if rows else default


def http(method, url, token=None, body=None, headers=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode() or "null")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, raw


def login():
    st, body = http("POST", GATEWAY + "/api/auth/login",
                    body={"username": "admin", "password": "admin123"})
    if st != 200 or not body or body.get("code") != 200:
        raise RuntimeError(f"登录失败 {st} {body}")
    return body["data"]["accessToken"]


def new_order(token, tag):
    st, body = http("POST", GATEWAY + "/api/orders", token=token,
                    body={"items": [{"productId": PRODUCT_ID, "quantity": 1}]},
                    headers={"X-Idempotency-Key": f"pay-query-{tag}-{int(time.time())}"})
    if st != 200 or body.get("code") != 200:
        raise RuntimeError(f"下单失败 {st} {body}")
    d = body["data"]
    return d["orderNo"], d["paymentNo"], d["totalAmount"]


def cancel(token, order_no):
    return http("POST", GATEWAY + f"/api/orders/{order_no}/cancel", token=token, body={})


def confirm_paid(payment_no, amount):
    """模拟用户在渠道那边真的付了款——但回调不会推给我们"""
    st, body = http("POST", f"{PAYMENT}/internal/mock-channel/trades/{payment_no}?amount={amount}",
                    headers={"X-Internal-Key": INTERNAL_KEY})
    if st != 200 or body.get("code") != 200:
        raise RuntimeError(f"模拟渠道收款失败 {st} {body}")
    return body["data"]["tradeNo"]


def shift_payment_time(payment_no, minutes):
    """把支付单的创建时间往前挪，绕过 stale-minutes 下限 / 触发 max-age-minutes 上限"""
    sql(f"update yichen_payment.t_payment set create_time = now() - interval {minutes} minute "
        f"where payment_no='{payment_no}'")


def order_status(order_no):
    return scalar(f"select status from yichen_order.t_order where order_no='{order_no}'")


def payment_status(payment_no):
    return scalar(f"select status from yichen_payment.t_payment where payment_no='{payment_no}'")


def refund_count(order_no):
    return int(scalar(f"select count(*) from yichen_payment.t_refund where order_no='{order_no}'", "0"))


def stock():
    return int(scalar(f"select available from yichen_inventory.t_inventory where product_id={PRODUCT_ID}", "0"))


def main():
    print("=== 主动查单：回调丢失的兜底 ===")

    print("\n[A] 服务就绪")
    for _ in range(30):
        try:
            with urllib.request.urlopen(GATEWAY + "/actuator/health", timeout=5) as r:
                if r.status == 200:
                    break
        except Exception:
            pass
        time.sleep(2)
    else:
        check("服务就绪", False, "60 秒内网关没起来")
        return 1
    token = login()
    # 光看 /actuator/health 不够：payment 刚重启时网关健康、order 侧 Feign 熔断还没恢复，
    # 真下第一单会拿到 503。用一个探针单把整条链路走通再开始
    probe_order = None
    for _ in range(15):
        try:
            probe_order, probe_pay, _amount = new_order(token, "probe")
            break
        except Exception as exc:
            print(f"  等待下单链路就绪：{str(exc)[:60]}")
            time.sleep(6)
    if probe_order is None:
        check("下单链路就绪", False, "90 秒内下不了单（order→payment 链路不通）")
        return 1
    cancel(token, probe_order)
    check("下单链路就绪", True)

    stock0 = stock()

    # ---- 三个场景一起造，然后只等一轮 ----
    print("\n[B] 造场景：回调丢失 / 订单已取消 / 超出时间窗")
    lost_order, lost_pay, lost_amount = new_order(token, "lost")
    confirm_paid(lost_pay, lost_amount)
    shift_payment_time(lost_pay, 5)
    print(f"  回调丢失：order={lost_order} payment={lost_pay}")

    closed_order, closed_pay, closed_amount = new_order(token, "closed")
    cancel(token, closed_order)
    confirm_paid(closed_pay, closed_amount)
    shift_payment_time(closed_pay, 5)
    print(f"  已取消后收款：order={closed_order} payment={closed_pay}")

    stale_order, stale_pay, stale_amount = new_order(token, "stale")
    confirm_paid(stale_pay, stale_amount)
    shift_payment_time(stale_pay, 40)  # 超过 max-age-minutes=30
    print(f"  超窗口：order={stale_order} payment={stale_pay}")

    # 中间那个现在是 CLOSED：取消订单时已经把关单和支付单同步关掉了（第五十一轮）。
    # 钱随后才到渠道，所以它落在"订单已取消 + 支付单已关闭"——正是主动查单也要扫 CLOSED 的原因。
    lost_state, closed_state, stale_state = (
        payment_status(lost_pay), payment_status(closed_pay), payment_status(stale_pay))
    check("三个场景都已就位",
          lost_state == "WAIT_PAY" and closed_state in ("WAIT_PAY", "CLOSED") and stale_state == "WAIT_PAY",
          f"{lost_state}/{closed_state}/{stale_state}")

    print(f"\n[C] 等 {WAIT_SECONDS} 秒（主动查单 60 秒一轮）")
    time.sleep(WAIT_SECONDS)

    # ---- 场景一：补成已支付 ----
    check("回调丢失的单被补成已支付", order_status(lost_order) == "PAID",
          f"订单状态 {order_status(lost_order)}，还停在待支付")
    check("支付单同步置为 PAID", payment_status(lost_pay) == "PAID", payment_status(lost_pay))
    # 用流水验比看总库存准：这一批造了 3 单，其中一单还会被取消回补，
    # 总库存的净变化不好归因。直接看这笔订单自己的流水
    lost_deduct = int(scalar(
        f"select count(*) from yichen_inventory.t_inventory_log "
        f"where order_no='{lost_order}' and type='DEDUCT'", "0"))
    lost_rollback = int(scalar(
        f"select count(*) from yichen_inventory.t_inventory_log "
        f"where order_no='{lost_order}' and type='ROLLBACK'", "0"))
    check("这笔订单扣了库存且没被回补", lost_deduct == 1 and lost_rollback == 0,
          f"DEDUCT={lost_deduct} ROLLBACK={lost_rollback}，回补了就说明订单被当成失败了")

    # ---- 场景二：订单已关闭，必须退款 ----
    check("订单保持 CANCELLED", order_status(closed_order) == "CANCELLED", order_status(closed_order))
    check("支付单被补成 PAID（钱确实收了）", payment_status(closed_pay) == "PAID", payment_status(closed_pay))
    check("自动建了退款单", refund_count(closed_order) == 1,
          f"退款单 {refund_count(closed_order)} 条，钱收了却没退")

    # ---- 场景三：超窗口不查 ----
    check("超出时间窗的单不被查", order_status(stale_order) == "PENDING_PAYMENT",
          f"订单状态 {order_status(stale_order)}，说明 max-age-minutes 没生效")
    check("超窗口的支付单保持 WAIT_PAY", payment_status(stale_pay) == "WAIT_PAY", payment_status(stale_pay))

    # ---- 幂等：再等一轮，不能重复发事件 ----
    print(f"\n[D] 再等 {WAIT_SECONDS} 秒，确认不重复发事件")
    time.sleep(WAIT_SECONDS)
    check("补单后不重复发事件（未多出退款）", refund_count(lost_order) == 0,
          f"订单 {lost_order} 多出 {refund_count(lost_order)} 条退款，说明事件发了两次")
    check("订单仍是 PAID", order_status(lost_order) == "PAID", order_status(lost_order))

    # ---- 清理 ----
    print("\n[E] 清理")
    for order_no, status in ((stale_order, "PENDING_PAYMENT"),):
        if order_status(order_no) == status:
            cancel(token, order_no)
    sql(f"update yichen_inventory.t_inventory set available = 60 where product_id = {PRODUCT_ID}")
    subprocess.run(
        COMPOSE + ["exec", "-T", "redis", "redis-cli", "DEL", f"yichen:inventory:{PRODUCT_ID}"],
        capture_output=True, timeout=30,
    )
    print("  库存已重置为 60")

    print(f"\n=== 结果：{passed} 通过 / {failed} 失败 ===")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        import traceback

        tb = traceback.format_exc()
        print(tb)
        print("::error::主动查单脚本异常 " + " | ".join(tb.strip().splitlines()[-6:])[:900])
        sys.exit(1)