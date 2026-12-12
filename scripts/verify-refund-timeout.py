#!/usr/bin/env python3
"""退款链路的时间边界：渠道调用超时后，不能再自动重试。

退款最怕的不是失败，是"不知道成没成"。

`RefundService.execute` 调渠道时原来没有任何超时约束：渠道卡住，调用线程就跟着卡住。
更麻烦的是执行租约只有 60 秒——渠道卡 61 秒，租约过期，另一个线程能抢到同一张单
再打一次款。这不是"重试"，是重复退款，真金白银。

修法两层：

1. 渠道调用套硬超时（`yichen.refund.channel-timeout-millis`，默认 5 秒，用虚拟线程跑），
   并且**必须小于执行租约**——配错直接启动失败，不留"偶尔重复退款"这种偶发故障；
2. 超时的语义是"结果未知"，不是"失败"：
   - 状态置 UNKNOWN，退出自动重试队列（`findRetryable` 只捞 REQUIRED / REFUNDING）；
   - 不再自动打渠道；
   - 只能人工去渠道后台确认后，用 `POST /internal/refunds/{refundNo}/resolve` 落定。

用法：
    python3 scripts/verify-refund-timeout.py
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8088")
PAYMENT = "http://127.0.0.1:8205"
NACOS = "http://127.0.0.1:8848"
DATA_ID = "yichen-payment-service.yaml"
GROUP = "YICHEN"
TENANT = "public"
DELAY_KEY = "yichen.refund.mock-delay-millis"
DELAY_VALUE = 8000
COMPOSE = ("docker", "compose", "-f", "deploy/docker-compose.yml")
INTERNAL_KEY = "yichen-internal-dev-key"
PRODUCT_ID = 1001
START_STOCK = 60

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


def http(method, url, token=None, body=None, headers=None, timeout=60, raw=False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode() or ""
            return resp.status, (text if raw else json.loads(text or "{}"))
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read().decode()
            return exc.code, (text if raw else json.loads(text or "{}"))
        except Exception:  # noqa: BLE001
            return exc.code, {}
    except Exception:  # noqa: BLE001
        return 0, {}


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


def read_nacos():
    q = urllib.parse.urlencode({"dataId": DATA_ID, "group": GROUP, "tenant": TENANT})
    st, body = http("GET", NACOS + "/nacos/v1/cs/configs?" + q, raw=True)
    if st == 200 and body and "config data not exist" not in body:
        return body
    return None


def publish_nacos(content):
    form = urllib.parse.urlencode(
        {"dataId": DATA_ID, "group": GROUP, "tenant": TENANT, "type": "yaml", "content": content}
    )
    req = urllib.request.Request(NACOS + "/nacos/v1/cs/configs", data=form.encode(), method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode().strip()


def delete_nacos():
    q = urllib.parse.urlencode({"dataId": DATA_ID, "group": GROUP, "tenant": TENANT})
    req = urllib.request.Request(NACOS + "/nacos/v1/cs/configs?" + q, method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read().decode().strip()
    except urllib.error.HTTPError:
        return "already-gone"


def with_delay(base, millis):
    lines = [ln for ln in (base or "").splitlines() if not ln.strip().startswith(DELAY_KEY)]
    lines.append("{}: {}".format(DELAY_KEY, millis))
    return "\n".join(lines) + "\n"


def login():
    for _ in range(15):
        st, body = http("POST", GATEWAY + "/api/auth/login", body={"username": "admin", "password": "admin123"})
        if st == 200:
            return body["data"]["accessToken"]
        time.sleep(1)
    return None


def paid_order(token, tag):
    """下单 → 支付成功，返回 (orderNo, paymentNo, amount)"""
    st, body = http(
        "POST",
        GATEWAY + "/api/orders",
        token=token,
        body={"items": [{"productId": PRODUCT_ID, "quantity": 1}]},
        headers={"X-Idempotency-Key": "refund-to-{}-{}".format(int(time.time()), tag)},
    )
    if st != 200:
        return None, None, None
    data = body.get("data", {})
    order_no, pay_no = data.get("orderNo"), data.get("paymentNo")
    st, body = http("POST", GATEWAY + "/api/payments/{}/mock-pay".format(pay_no), token=token)
    time.sleep(1.5)
    amount = sql("yichen_payment", "select amount from t_payment where payment_no='{}';".format(pay_no))
    return order_no, pay_no, amount


def create_refund(order_no, pay_no, amount):
    st, body = http(
        "POST",
        PAYMENT + "/internal/refunds",
        body={"orderNo": order_no, "paymentNo": pay_no, "amount": float(amount), "reason": "验证渠道超时"},
        headers={"X-Internal-Key": INTERNAL_KEY},
    )
    if st != 200:
        return None, body
    return body["data"]["refundNo"], body


def execute_refund(refund_no):
    started = time.time()
    st, body = http(
        "POST",
        PAYMENT + "/internal/refunds/{}/mock-refund".format(refund_no),
        headers={"X-Internal-Key": INTERNAL_KEY},
        timeout=120,
    )
    return st, body, round(time.time() - started, 1)


def refund_row(refund_no):
    rows = sql(
        "yichen_payment",
        "select status, attempts, ifnull(fail_reason,''), ifnull(refund_time,'') "
        "from t_refund where refund_no='{}';".format(refund_no),
    )
    return rows.split("\t") if rows else []


def in_retry_queue(refund_no):
    """和 RefundRetryJob 的 findRetryable 用完全一样的条件"""
    rows = sql(
        "yichen_payment",
        "select count(*) from t_refund where refund_no='{}' and status in ('REQUIRED','REFUNDING') "
        "and attempts < 3;".format(refund_no),
    )
    return int(rows or 0) > 0


def reset_stock():
    sql("yichen_inventory", "update t_inventory set available = {} where product_id = {};".format(START_STOCK, PRODUCT_ID))
    subprocess.run(
        [*COMPOSE, "exec", "-T", "redis", "redis-cli", "DEL", "yichen:inventory:{}".format(PRODUCT_ID)],
        capture_output=True,
        timeout=60,
    )


def main():
    token = login()
    if not token:
        bad("A 登录", "拿不到 token")
        return finish()
    order_no, pay_no, amount = paid_order(token, "probe")
    if not order_no or not amount:
        bad("A 支付链路就绪", "下单或支付失败")
        return finish()
    ok("A 支付链路就绪", "payment={} amount={}".format(pay_no, amount))

    original = read_nacos()
    try:
        reset_stock()

        print("\n[B] 渠道正常时退款要走通")
        refund_no, body = create_refund(order_no, pay_no, amount)
        if not refund_no:
            bad("B 建退款单", str(body))
            return finish()
        st, body, elapsed = execute_refund(refund_no)
        row = refund_row(refund_no)
        if row and row[0] == "REFUNDED" and row[3]:
            ok("B 渠道正常能退成", "status=REFUNDED {} 秒，退款时间已写".format(elapsed))
        else:
            bad("B 渠道正常能退成", "行={}".format(row))

        print("\n[C] 渠道慢到超时：必须判成「结果未知」，不是「失败」")
        publish_nacos(with_delay(original, DELAY_VALUE))
        time.sleep(12)

        order_no2, pay_no2, amount2 = paid_order(token, "slow")
        if not order_no2:
            bad("C 造场景", "下单失败")
            return finish()
        refund_no2, body = create_refund(order_no2, pay_no2, amount2)
        if not refund_no2:
            bad("C 建退款单", str(body))
            return finish()

        st, body, elapsed = execute_refund(refund_no2)
        row = refund_row(refund_no2)
        if st >= 400 and "结果未知" in json.dumps(body, ensure_ascii=False):
            ok("C 超时接口明确回「结果未知」", "HTTP {} {} 秒".format(st, elapsed))
        else:
            bad("C 超时接口明确回「结果未知」", "HTTP {} body={}".format(st, body))

        if row and row[0] == "UNKNOWN":
            ok("D 状态落在 UNKNOWN", "attempts={} 原因={}".format(row[1], row[2][:40]))
        else:
            bad("D 状态落在 UNKNOWN", "行={}".format(row))

        # 5 秒超时、渠道要 8 秒：接口必须 6 秒左右回来，不能被渠道拖到 8 秒
        if elapsed < 7.5:
            ok("E 渠道超时真的生效", "{} 秒返回（渠道要 8 秒）".format(elapsed))
        else:
            bad("E 渠道超时真的生效", "{} 秒 —— 跟着渠道等完了，超时没生效".format(elapsed))

        if not in_retry_queue(refund_no2):
            ok("F 已退出自动重试队列", "findRetryable 的条件查不到它")
        else:
            bad("F 已退出自动重试队列", "还在重试队列里 —— 下一轮会再打一次款")

        print("\n[G] 结果未知的单不能被自动/手工重打")
        st, body, _ = execute_refund(refund_no2)
        row = refund_row(refund_no2)
        if st >= 400 and row and row[0] == "UNKNOWN":
            ok("G 再执行被拒", "HTTP {}，状态仍是 UNKNOWN".format(st))
        else:
            bad("G 再执行被拒", "HTTP {} 行={}".format(st, row))

        print("\n[H] 人工对账后收尾")
        st, body = http(
            "POST",
            PAYMENT + "/internal/refunds/{}/resolve?status=REFUNDED".format(refund_no2),
            headers={"X-Internal-Key": INTERNAL_KEY},
        )
        row = refund_row(refund_no2)
        if st == 200 and row and row[0] == "REFUNDED" and row[3]:
            ok("H 人工落成 REFUNDED", "状态与退款时间都写上了")
        else:
            bad("H 人工落成 REFUNDED", "HTTP {} 行={}".format(st, row))

        st, _ = http(
            "POST",
            PAYMENT + "/internal/refunds/{}/resolve?status=FAILED".format(refund_no2),
            headers={"X-Internal-Key": INTERNAL_KEY},
        )
        if st >= 400:
            ok("I 已收尾的单不能再改", "HTTP {}".format(st))
        else:
            bad("I 已收尾的单不能再改", "HTTP {} —— 非 UNKNOWN 状态被改掉了".format(st))

        st, body = http(
            "GET", PAYMENT + "/internal/refunds/unknown/count", headers={"X-Internal-Key": INTERNAL_KEY}
        )
        if st == 200 and isinstance(body.get("data"), int):
            ok("J 能查到还有几笔悬着", "unknown={}".format(body["data"]))
        else:
            bad("J 能查到还有几笔悬着", "HTTP {} body={}".format(st, body))
    finally:
        # 注意：这里不能走 delete_nacos。Nacos 删掉 dataId 不会给客户端推"清空"，
        # Environment 会一直留着上次的 8000——后续所有退款都会被判超时。
        # 必须显式发布一份 delay=0，客户端才收得到推送。
        publish_nacos(with_delay(original or "", 0))
        reset_stock()
        print("库存已恢复为 {}，Nacos 配置已还原".format(START_STOCK))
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
