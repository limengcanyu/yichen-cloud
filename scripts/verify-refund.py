#!/usr/bin/env python3
"""退款链路验收：金额上限、部分退款、幂等、执行状态机。

跑之前需要全栈已启动（deploy/docker-compose.yml），并且 1001 有库存。

用法:
    python3 scripts/verify-refund.py
    python3 scripts/verify-refund.py --product 1002 --rounds 1
"""

import argparse
import hashlib
import hmac
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from decimal import Decimal

SECRET = "yichen-callback-secret-mock"
INTERNAL_KEY = {"X-Internal-Key": "yichen-internal-dev-key"}

failures = []


def http(method, url, body=None, token=None, headers=None):
    hdrs = {"Content-Type": "application/json"}
    if token:
        hdrs["Authorization"] = "Bearer " + token
    if headers:
        hdrs.update(headers)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read() or b"{}"
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"message": raw.decode(errors="replace")[:120]}


def check(name, ok, detail=""):
    print(("  [PASS] " if ok else "  [FAIL] ") + name + (("  " + detail) if detail else ""))
    if not ok:
        failures.append(name)


def login(base):
    status, body = http("POST", base + "/api/auth/login", {"username": "admin", "password": "admin123"})
    if status != 200 or not body.get("data"):
        raise RuntimeError("登录失败 %s %s" % (status, body))
    return body["data"]["accessToken"]


def create_paid_order(base, token, product_id):
    """下单并回调置为已支付，返回 (orderNo, paymentNo, amount)。"""
    status, body = http(
        "POST",
        base + "/api/orders",
        {"items": [{"productId": product_id, "quantity": 1}]},
        token,
        {"X-Idempotency-Key": str(uuid.uuid4())},
    )
    if status != 200 or not body.get("data"):
        raise RuntimeError("下单失败 %s %s（商品 %s 库存不足？先重置库存）" % (status, body, product_id))
    data = body["data"]
    order_no, payment_no = data["orderNo"], data["paymentNo"]
    amount = Decimal(str(data["totalAmount"])).quantize(Decimal("0.01"))

    trade = "TRADE" + uuid.uuid4().hex[:16]
    ts = int(time.time() * 1000)
    nonce = uuid.uuid4().hex[:16]
    canonical = "\n".join(["mock", payment_no, trade, "%.2f" % amount, "SUCCESS", str(ts), nonce])
    sign = hmac.new(SECRET.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    status, body = http(
        "POST",
        base + "/api/payments/callback/mock",
        {
            "paymentNo": payment_no,
            "channelTradeNo": trade,
            "amount": float(amount),
            "status": "SUCCESS",
            "timestamp": ts,
            "nonce": nonce,
        },
        None,
        {"X-Pay-Signature": sign},
    )
    if status != 200:
        raise RuntimeError("支付回调失败 %s %s" % (status, body))
    # 等订单侧消费 PAYMENT_SUCCEEDED 把订单置为 PAID，退款才拿得到 PAID 的支付单
    for _ in range(20):
        status, body = http("GET", base + "/api/orders/" + order_no, None, token)
        if status == 200 and (body.get("data") or {}).get("status") == "PAID":
            break
        time.sleep(0.5)
    return order_no, payment_no, amount


def refund_create(payment_base, order_no, payment_no, amount):
    return http(
        "POST",
        payment_base + "/internal/refunds",
        {"orderNo": order_no, "paymentNo": payment_no, "amount": float(amount), "reason": "验收脚本"},
        None,
        INTERNAL_KEY,
    )


def refund_execute(payment_base, refund_no):
    return http("POST", payment_base + "/internal/refunds/" + refund_no + "/mock-refund", None, None, INTERNAL_KEY)


def refund_by_order(payment_base, order_no):
    return http("GET", payment_base + "/internal/refunds/by-order/" + order_no, None, None, INTERNAL_KEY)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8088", help="网关地址")
    parser.add_argument("--payment", default="http://127.0.0.1:8205", help="payment-service 直连地址")
    parser.add_argument("--product", type=int, default=1001)
    parser.add_argument(
        "--payment-container",
        default="yichen-cloud-payment-service-1",
        help="数渠道调用次数用的容器名，传空则跳过这条断言",
    )
    args = parser.parse_args()

    print("退款链路验收 base=%s payment=%s product=%d" % (args.base, args.payment, args.product))
    token = login(args.base)

    # --- 1. 超过支付金额必须拒绝 ---
    print("\n[1] 退款金额超过支付金额")
    order_no, payment_no, amount = create_paid_order(args.base, token, args.product)
    over = (amount + Decimal("100")).quantize(Decimal("0.01"))
    status, body = refund_create(args.payment, order_no, payment_no, over)
    check("退 %s 对支付单 %s 被拒绝" % (over, amount), status == 409, "实际 %s %s" % (status, body.get("message")))
    status, body = refund_by_order(args.payment, order_no)
    check("被拒绝后没有产生退款单", status == 404 or not (body or {}).get("data"), "实际 %s %s" % (status, body))

    # --- 2. 全额退款走完状态机 ---
    print("\n[2] 全额退款")
    status, body = refund_create(args.payment, order_no, payment_no, amount)
    check("全额退 %s 被接受" % amount, status == 200, "实际 %s %s" % (status, body.get("message")))
    refund_no = (body.get("data") or {}).get("refundNo", "")
    check("退款单初始状态 REQUIRED", (body.get("data") or {}).get("status") == "REQUIRED")
    status, body = refund_execute(args.payment, refund_no)
    check("执行退款成功", status == 200, "实际 %s %s" % (status, body.get("message")))
    check("退款单变为 REFUNDED", (body.get("data") or {}).get("status") == "REFUNDED",
          "实际 %s" % (body.get("data") or {}).get("status"))

    # --- 3. 同一订单重复建退款单：幂等复用，不新建 ---
    print("\n[3] 同一订单重复建退款单")
    status, body = refund_create(args.payment, order_no, payment_no, amount)
    check("重复建不退 5xx", status in (200, 409), "实际 %s %s" % (status, body.get("message")))
    if status == 200:
        check("复用同一退款单号", (body.get("data") or {}).get("refundNo") == refund_no,
              "期望 %s 实际 %s" % (refund_no, (body.get("data") or {}).get("refundNo")))

    # --- 4. 部分退款合法 ---
    print("\n[4] 部分退款（0.01 对全额）")
    order_no2, payment_no2, amount2 = create_paid_order(args.base, token, args.product)
    status, body = refund_create(args.payment, order_no2, payment_no2, Decimal("0.01"))
    check("部分退 0.01 被接受", status == 200, "实际 %s %s" % (status, body.get("message")))
    refund_no2 = (body.get("data") or {}).get("refundNo", "")
    status, body = refund_execute(args.payment, refund_no2)
    check("部分退款执行完成", status == 200 and (body.get("data") or {}).get("status") == "REFUNDED",
          "实际 %s" % (body.get("data") or {}).get("status"))
    check("退款金额保持 0.01 未被放大", Decimal(str((body.get("data") or {}).get("amount", -1))) == Decimal("0.01"))

    # --- 5. 并发执行同一张退款单：渠道只能被调一次 ---
    print("\n[5] 并发执行同一张退款单（20 线程）")
    order_no3, payment_no3, amount3 = create_paid_order(args.base, token, args.product)
    status, body = refund_create(args.payment, order_no3, payment_no3, amount3)
    refund_no3 = (body.get("data") or {}).get("refundNo", "")
    check("退款单已就绪", status == 200 and bool(refund_no3), "实际 %s" % status)

    from concurrent.futures import ThreadPoolExecutor

    time.sleep(1)
    with ThreadPoolExecutor(max_workers=20) as pool:
        codes = list(pool.map(lambda _: refund_execute(args.payment, refund_no3)[0], range(20)))
    check("20 并发没有 5xx", all(c < 500 for c in codes), "返回码 %s" % {c: codes.count(c) for c in set(codes)})
    time.sleep(1)
    status, body = refund_by_order(args.payment, order_no3)
    check("退款单最终 REFUNDED", (body.get("data") or {}).get("status") == "REFUNDED",
          "实际 %s" % (body.get("data") or {}).get("status"))

    # 只有日志能证明渠道实际被调了几次——数据库里只有一条单，看状态是发现不了重复打款的
    if args.payment_container:
        import subprocess

        digest = subprocess.run(
            ["docker", "logs", "--since", "10m", args.payment_container],
            capture_output=True,
            text=True,
        )
        calls = (digest.stdout + digest.stderr).count("渠道退款成功 refundNo=" + refund_no3)
        check("渠道只被调用 1 次", calls == 1, "实际 %d 次" % calls)
    else:
        print("  [SKIP] 未指定容器名，跳过渠道调用次数断言")

    # --- 6. 非法金额 ---
    print("\n[6] 非法金额")
    for bad in (0, -5):
        status, body = refund_create(args.payment, order_no2, payment_no2, Decimal(str(bad)))
        check("退 %s 元被参数校验拒绝" % bad, status == 400, "实际 %s %s" % (status, body.get("message")))

    print()
    if failures:
        print("FAILED %d 项: %s" % (len(failures), ", ".join(failures)))
        return 1
    print("PASS 退款链路 6 组场景全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())