#!/usr/bin/env python3
"""接口级回归冒烟。

只依赖 python3 标准库，跑在网关外面，通过 HTTP 断言真实行为（不是单测、不碰数据库）。
默认针对本机这套环境：网关 8088、MySQL 3307。

用法：
    python3 scripts/smoke.py                     # 全量
    python3 scripts/smoke.py --skip-health       # 跳过 7 个端口健康检查
    python3 scripts/smoke.py --base http://host:8088

退出码 0 表示全部通过，1 表示有失败项。失败项会把实际响应体打出来，方便直接定位。
"""

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

SERVICE_PORTS = {
    "gateway": 8088,
    "auth": 8200,
    "user": 8201,
    "product": 8202,
    "inventory": 8203,
    "order": 8204,
    "payment": 8205,
}

RESULTS = []

# 内部接口不走网关（网关不暴露 /internal/**），默认直连支付服务；密钥与各服务配置一致
INTERNAL_BASE = "http://127.0.0.1:8205"
INTERNAL_KEY = os.environ.get("YICHEN_INTERNAL_KEY", "yichen-internal-dev-key")
INVENTORY_BASE = os.environ.get("YICHEN_INVENTORY_BASE", "http://127.0.0.1:8203")
LAST_REFUND = {}
DUP_ORDER = {}


def http(method, url, token=None, body=None, headers=None, timeout=10):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as ex:
        raw = ex.read().decode("utf-8")
        try:
            return ex.code, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return ex.code, {"raw": raw}


def check(name, fn):
    try:
        detail = fn()
        RESULTS.append((True, name, detail or ""))
        print("  [OK]   %-46s %s" % (name, detail or ""))
    except AssertionError as ex:
        RESULTS.append((False, name, str(ex)))
        print("  [FAIL] %-46s %s" % (name, ex))
    except Exception as ex:  # noqa: BLE001 - 冒烟脚本把所有异常都当失败项
        RESULTS.append((False, name, "%s: %s" % (type(ex).__name__, ex)))
        print("  [FAIL] %-46s %s: %s" % (name, type(ex).__name__, ex))


def require(cond, msg):
    if not cond:
        raise AssertionError(msg)


def internal(method, path, body=None, base=None):
    """调用服务内部接口（绕过网关，需内部密钥）。只用于构造前置状态/读流水，业务断言仍走用户态接口。"""
    return http(method, (base or INTERNAL_BASE).rstrip("/") + path, body=body,
                headers={"X-Internal-Key": INTERNAL_KEY})


class Api:
    def __init__(self, base):
        self.base = base.rstrip("/")

    def login(self, username, password):
        status, body = http("POST", self.base + "/api/auth/login",
                            body={"username": username, "password": password})
        require(status == 200 and body and body.get("code") == 200,
                "登录失败 %s -> %s %s" % (username, status, body))
        return body["data"]["accessToken"]

    def inventory(self, product_id, token):
        status, body = http("GET", "%s/api/inventory/%s" % (self.base, product_id), token=token)
        require(status == 200 and body and body.get("code") == 200,
                "查库存失败 %s -> %s %s" % (product_id, status, body))
        return body["data"]["available"]

    def create_order(self, token, product_id, quantity=1, idem_key=None):
        key = idem_key or ("smoke-" + uuid.uuid4().hex[:12])
        status, body = http("POST", self.base + "/api/orders", token=token,
                            body={"items": [{"productId": product_id, "quantity": quantity}]},
                            headers={"X-Idempotency-Key": key})
        return (status, body), key

    def order(self, order_no, token):
        status, body = http("GET", "%s/api/orders/%s" % (self.base, order_no), token=token)
        require(status == 200 and body, "查订单失败 %s -> %s" % (order_no, status))
        return body

    def pay(self, payment_no, order_no, amount, token):
        status, body = http("POST", "%s/api/payments/%s/mock-pay" % (self.base, payment_no),
                            token=token, body={"channel": "WECHAT"})
        if status == 403 and body and body.get("code") == 403:
            # 模拟支付被关掉（生产模式）：改走带签名的渠道回调，断言的是同一条业务结果
            print("  [INFO] mock-pay 已关闭，改用支付回调通道")
            return self.pay_by_callback(payment_no, order_no, amount)
        return status, body

    def pay_by_callback(self, payment_no, order_no, amount):
        secret = os.environ.get("PAY_CALLBACK_SECRET_MOCK", "yichen-callback-secret-mock")
        ts = str(int(time.time() * 1000))
        nonce = uuid.uuid4().hex
        trade_no = "SMOKE" + nonce[:12].upper()
        canonical = "\n".join(["mock", payment_no, trade_no, "%.2f" % float(amount), "SUCCESS", ts, nonce])
        signature = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
        return http("POST", self.base + "/api/payments/callback/mock",
                    body={"paymentNo": payment_no, "channelTradeNo": trade_no, "amount": amount,
                          "status": "SUCCESS", "timestamp": int(ts), "nonce": nonce},
                    headers={"X-Pay-Signature": signature})

    def cancel(self, order_no, token):
        return http("POST", "%s/api/orders/%s/cancel" % (self.base, order_no), token=token)

    def wait_status(self, order_no, token, expected, timeout=6.0):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            body = self.order(order_no, token)
            last = body.get("data", {}).get("status")
            if last == expected:
                return last
            time.sleep(0.3)
        raise AssertionError("订单 %s 状态未变为 %s，实际 %s" % (order_no, expected, last))


def check_health():
    print("\n[1] 服务健康")
    for name, port in SERVICE_PORTS.items():
        def probe(name=name, port=port):
            req = urllib.request.Request("http://127.0.0.1:%s/actuator/health" % port)
            try:
                with urllib.request.urlopen(req, timeout=3) as resp:
                    require(resp.status == 200, "%s 返回 %s" % (name, resp.status))
                    return "port %s" % port
            except urllib.error.URLError as ex:
                raise AssertionError("%s(%s) 不可达: %s" % (name, port, ex))
        check("%s 健康" % name, probe)


def main():
    global INTERNAL_BASE
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8088")
    parser.add_argument("--internal-base", default=INTERNAL_BASE,
                        help="支付服务地址，用于构造退款前置状态（不走网关）")
    parser.add_argument("--skip-health", action="store_true")
    args = parser.parse_args()

    INTERNAL_BASE = args.internal_base
    api = Api(args.base)
    print("目标网关: %s" % api.base)

    if not args.skip_health:
        check_health()

    print("\n[2] 登录与鉴权")
    tokens = {}

    def login_all():
        tokens["admin"] = api.login("admin", "admin123")
        tokens["demo"] = api.login("demo", "admin123")
        return "admin / demo"
    check("admin 与 demo 登录", login_all)

    def bad_password():
        status, body = http("POST", api.base + "/api/auth/login",
                            body={"username": "admin", "password": "wrong"})
        require(status == 401, "期望 401，实际 %s" % status)
        require(body.get("code") == 1002, "期望业务码 1002，实际 %s" % body.get("code"))
        return "401 / 1002"
    check("错误密码被拒", bad_password)

    def bad_token():
        status, body = http("GET", api.base + "/api/auth/me", token="not-a-token")
        require(status == 401, "期望 401，实际 %s" % status)
        return "401"
    check("无效令牌被拒", bad_token)

    def unknown_path():
        status, _ = http("GET", api.base + "/api/no-such-endpoint", token=tokens["admin"])
        require(status == 404, "期望 404，实际 %s" % status)
        return "404"
    check("未知路径返回 404", unknown_path)

    print("\n[3] 主链路：下单 → 扣库存 → 支付 → 已支付")
    flow = {}

    def place_order():
        before = api.inventory(1001, tokens["admin"])
        (status, body), key = api.create_order(tokens["admin"], 1001, 1)
        require(status == 200 and body.get("code") == 200, "下单失败 %s %s" % (status, body))
        data = body["data"]
        require(data["status"] == "PENDING_PAYMENT", "初始状态异常 %s" % data["status"])
        after = api.inventory(1001, tokens["admin"])
        require(after == before - 1, "库存应 %s->%s，实际 %s" % (before, before - 1, after))
        flow.update(order_no=data["orderNo"], payment_no=data["paymentNo"], idem_key=key,
                    admin_before=before, amount=data["totalAmount"])
        return "%s 库存 %s->%s" % (data["orderNo"], before, after)
    check("下单并扣减库存", place_order)

    def pay_and_settle():
        status, body = api.pay(flow["payment_no"], flow["order_no"], flow["amount"], tokens["admin"])
        require(status == 200 and body.get("code") == 200, "支付失败 %s %s" % (status, body))
        return api.wait_status(flow["order_no"], tokens["admin"], "PAID")
    check("支付后订单变 PAID（3 秒内）", pay_and_settle)

    print("\n[4] 越权与错误契约")

    def other_user_order():
        status, body = http("GET", "%s/api/orders/%s" % (api.base, flow["order_no"]), token=tokens["demo"])
        require(status == 403, "期望 403，实际 %s %s" % (status, body))
        return "403"
    check("他人订单不可见", other_user_order)

    def user_list_forbidden():
        status, body = http("GET", api.base + "/api/users?pageNum=1&pageSize=5", token=tokens["demo"])
        require(status == 403, "期望 403，实际 %s %s" % (status, body))
        return "403"
    check("普通用户查用户列表被拒", user_list_forbidden)

    def product_missing():
        (status, body), _ = api.create_order(tokens["admin"], 999999, 1)
        require(status == 404, "期望 404，实际 %s" % status)
        require(body.get("code") == 2001, "期望 2001，实际 %s" % body.get("code"))
        return "404 / 2001"
    check("下单不存在的商品", product_missing)

    def stock_not_enough():
        (status, body), _ = api.create_order(tokens["admin"], 1003, 999)
        require(status == 409, "期望 409，实际 %s" % status)
        require(body.get("code") == 3001, "期望 3001，实际 %s" % body.get("code"))
        return "409 / 3001"
    check("下单超出库存", stock_not_enough)

    def duplicate_submit():
        (status, body), key = api.create_order(tokens["admin"], 1002, 1)
        require(status == 200, "首次下单失败 %s %s" % (status, body))
        order_no = body["data"]["orderNo"]
        status2, body2 = api.create_order(tokens["admin"], 1002, 1, idem_key=key)[0]
        require(status2 == 409, "期望 409，实际 %s %s" % (status2, body2))
        require(body2.get("code") == 4003, "期望 4003，实际 %s" % body2.get("code"))
        # 顺手把这单取消掉，避免留脏数据
        api.cancel(order_no, tokens["admin"])
        return "409 / 4003"
    check("同一幂等键重复提交", duplicate_submit)

    print("\n[5] 取消订单")

    def cancel_and_restore():
        before = api.inventory(1002, tokens["admin"])
        (status, body), _ = api.create_order(tokens["admin"], 1002, 1)
        require(status == 200, "下单失败 %s %s" % (status, body))
        order_no = body["data"]["orderNo"]
        mid = api.inventory(1002, tokens["admin"])
        require(mid == before - 1, "下单后库存应减 1，实际 %s->%s" % (before, mid))
        status, body = api.cancel(order_no, tokens["admin"])
        require(status == 200 and body.get("code") == 200, "取消失败 %s %s" % (status, body))
        require(body["data"]["status"] == "CANCELLED", "取消后状态异常 %s" % body["data"]["status"])
        after = api.inventory(1002, tokens["admin"])
        require(after == before, "取消后库存应回到 %s，实际 %s" % (before, after))
        return "%s 库存 %s->%s->%s" % (order_no, before, mid, after)
    check("取消待支付订单并回补库存", cancel_and_restore)

    def cancel_already_paid():
        status, body = api.cancel(flow["order_no"], tokens["admin"])
        require(status == 409, "期望 409，实际 %s %s" % (status, body))
        require(body.get("code") == 4002, "期望 4002，实际 %s" % body.get("code"))
        return "409 / 4002"
    check("已支付订单不可取消", cancel_already_paid)

    def cancel_other_users():
        (status, body), _ = api.create_order(tokens["admin"], 1001, 1)
        require(status == 200, "下单失败 %s %s" % (status, body))
        order_no = body["data"]["orderNo"]
        status, body = api.cancel(order_no, tokens["demo"])
        require(status == 403, "期望 403，实际 %s %s" % (status, body))
        # 清理：本人取消
        api.cancel(order_no, tokens["admin"])
        return "403"
    check("不能取消他人订单", cancel_other_users)

    print("\n[6] 退款对用户可见")

    def refund_visible():
        # 造一笔"已支付且有退款"的售后单：下单 -> 支付 -> 内部建退款单（支付单必须 PAID 且订单号匹配）
        (status, body), _ = api.create_order(tokens["admin"], 1001, 1)
        require(status == 200, "下单失败 %s %s" % (status, body))
        order_no, payment_no = body["data"]["orderNo"], body["data"]["paymentNo"]
        amount = body["data"]["totalAmount"]
        status, body = api.pay(payment_no, order_no, amount, tokens["admin"])
        require(status == 200 and body.get("code") == 200, "支付失败 %s %s" % (status, body))
        api.wait_status(order_no, tokens["admin"], "PAID")

        status, body = internal("POST", "/internal/refunds",
                                {"orderNo": order_no, "paymentNo": payment_no,
                                 "amount": amount, "reason": "smoke 售后退款"})
        require(status == 200 and body.get("code") == 200, "建退款单失败 %s %s" % (status, body))
        refund_no = body["data"]["refundNo"]
        require(body["data"]["status"] == "REQUIRED", "建单后状态异常 %s" % body["data"]["status"])

        detail = api.order(order_no, tokens["admin"])["data"]
        require(detail.get("refund") is not None, "订单详情未展示退款信息：%s" % detail)
        require(detail["refund"]["refundNo"] == refund_no, "退款单号不一致 %s" % detail["refund"])
        require(detail["refund"]["status"] == "REQUIRED", "退款状态应为 REQUIRED，实际 %s" % detail["refund"])
        LAST_REFUND.update(orderNo=order_no, refundNo=refund_no)
        return "%s 退款 REQUIRED 可见" % order_no
    check("已支付订单退款可见（REQUIRED）", refund_visible)

    def refund_settled_visible():
        order_no = LAST_REFUND["orderNo"]
        refund_no = LAST_REFUND["refundNo"]
        status, body = internal("POST", "/internal/refunds/%s/mock-refund" % refund_no)
        require(status == 200 and body.get("code") == 200, "执行退款失败 %s %s" % (status, body))
        require(body["data"]["status"] == "REFUNDED", "退款状态异常 %s" % body["data"]["status"])

        refund = api.order(order_no, tokens["admin"])["data"]["refund"]
        require(refund is not None and refund["status"] == "REFUNDED",
                "订单详情退款状态未同步为 REFUNDED：%s" % refund)
        require(refund["refundTime"], "退款完成时间缺失：%s" % refund)
        return "%s REFUNDED 退款时间已落库" % order_no
    check("退款完成后订单详情同步（REFUNDED）", refund_settled_visible)

    def refund_not_leaked():
        order_no = LAST_REFUND["orderNo"]
        status, body = http("GET", "%s/api/orders/%s" % (api.base, order_no), token=tokens["demo"])
        require(status == 403, "他人订单含退款信息应 403，实际 %s %s" % (status, body))
        return "403"
    check("他人订单的退款信息不可见", refund_not_leaked)

    print("\n[7] 库存一致性")

    def duplicate_item_merged():
        # 同一商品两行 1 + 2：金额按 3 件算，库存必须也扣 3——只扣 1 件就是超卖
        before = api.inventory(1001, tokens["admin"])
        status, body = http("POST", api.base + "/api/orders", token=tokens["admin"],
                            body={"items": [{"productId": 1001, "quantity": 1},
                                            {"productId": 1001, "quantity": 2}]},
                            headers={"X-Idempotency-Key": "smoke-dup-" + uuid.uuid4().hex[:12]})
        require(status == 200 and body.get("code") == 200, "下单失败 %s %s" % (status, body))
        data = body["data"]
        require(len(data["items"]) == 1, "明细应合并为 1 行，实际 %s" % data["items"])
        require(data["items"][0]["quantity"] == 3, "合并后数量应为 3，实际 %s" % data["items"][0]["quantity"])
        after = api.inventory(1001, tokens["admin"])
        require(after == before - 3, "库存应扣 3 件：%s->%s" % (before, after))
        DUP_ORDER["orderNo"] = data["orderNo"]
        DUP_ORDER["before"] = before
        return "%s 金额 %s，库存 %s->%s" % (data["orderNo"], data["totalAmount"], before, after)
    check("同一商品多行合并扣减", duplicate_item_merged)

    def inventory_flow_visible():
        order_no = DUP_ORDER["orderNo"]
        status, body = internal("GET", "/internal/inventory/logs/" + order_no, base=INVENTORY_BASE)
        require(status == 200 and body.get("code") == 200, "查流水失败 %s %s" % (status, body))
        flows = body["data"]
        deduct = [f for f in flows if f["type"] == "DEDUCT"]
        require(len(deduct) == 1, "应只有 1 条 DEDUCT 流水，实际 %s" % flows)
        require(deduct[0]["quantity"] == 3, "流水数量应为 3，实际 %s" % deduct[0]["quantity"])
        # 取消后应有一条 ROLLBACK 流水，库存回到下单前
        api.cancel(order_no, tokens["admin"])
        status, body = internal("GET", "/internal/inventory/logs/" + order_no, base=INVENTORY_BASE)
        types = [f["type"] for f in body["data"]]
        require("ROLLBACK" in types, "取消后应有 ROLLBACK 流水，实际 %s" % types)
        require(api.inventory(1001, tokens["admin"]) == DUP_ORDER["before"],
                "取消后库存未回到 %s" % DUP_ORDER["before"])
        return "流水 %s，库存已回补" % types
    check("库存流水可查且回补留痕", inventory_flow_visible)

    passed = sum(1 for ok, _, _ in RESULTS if ok)
    failed = len(RESULTS) - passed
    print("\n" + "=" * 60)
    print("结果: %d 通过 / %d 失败 / 共 %d 项" % (passed, failed, len(RESULTS)))
    if failed:
        print("失败项:")
        for ok, name, detail in RESULTS:
            if not ok:
                print("  - %s: %s" % (name, detail))
    print("=" * 60)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())