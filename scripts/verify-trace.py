#!/usr/bin/env python3
"""链路追踪验证：一次下单，确认 trace 真的跨服务串联，而不是每个服务各说各话。

验四件事：
  A 下单响应头带 X-Trace-Id（traceId 从入口就开始）
  B Zipkin 里能查到这条 trace
  C 参与服务覆盖 gateway/order/inventory/product/payment 五方
  D 每个下游都有 SERVER span，order 侧有对应的 CLIENT span（传播方向对）

这四项之外最常见的事故是「配置看起来完整、实际一条 trace 都没有」：
Boot 4 把 zipkin endpoint 改名成 management.tracing.export.zipkin.endpoint，
旧名 management.zipkin.tracing.endpoint 会被静默忽略并回落到 localhost，
容器里连不通只会打一条 WARN 然后继续丢 span。只有实跑才能发现。
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

GATEWAY = os.environ.get("GATEWAY", "http://127.0.0.1:8088")
ZIPKIN = os.environ.get("ZIPKIN_URL", "http://127.0.0.1:9411")
USERNAME = os.environ.get("SMOKE_USER", "admin")
PASSWORD = os.environ.get("SMOKE_PASS", "admin123")
TRACE_WAIT_SECONDS = int(os.environ.get("TRACE_WAIT_SECONDS", "20"))

REQUIRED_SERVICES = {
    "yichen-gateway",
    "yichen-order-service",
    "yichen-inventory-service",
    "yichen-product-service",
    "yichen-payment-service",
}
# 下游 SERVER span 名字里必须出现的路径片段，用来确认"真的打到了下游"
DOWNSTREAM_SERVER_SPANS = {
    "yichen-inventory-service": "/internal/inventory/deduct",
    "yichen-product-service": "/internal/products/",
    "yichen-payment-service": "/internal/payments",
}

results = []


def ok(name, detail=""):
    results.append((True, name))
    print("[PASS] {}{}".format(name, " — " + detail if detail else ""))


def bad(name, detail=""):
    results.append((False, name))
    msg = name + (" — " + detail if detail else "")
    print("[FAIL] " + msg)
    print("::error::链路追踪 " + msg)


def http(method, url, token=None, body=None, headers=None, timeout=20):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read().decode()


def get_json(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def preflight(timeout_seconds=15):
    """Zipkin 不可达时给一句人话，而不是让 URLError 把栈打出来。"""
    deadline = time.time() + timeout_seconds
    last = ""
    while time.time() < deadline:
        try:
            get_json(ZIPKIN + "/api/v2/services", timeout=3)
            return True, ""
        except Exception as exc:  # noqa: BLE001 - 任何失败都等价于"没起来"
            last = "{}: {}".format(type(exc).__name__, exc)
            time.sleep(1)
    return False, last


def login():
    status, _, body = http(
        "POST",
        GATEWAY + "/api/auth/login",
        body={"username": USERNAME, "password": PASSWORD},
    )
    if status != 200:
        raise SystemExit("登录失败: HTTP {} {}".format(status, body[:200]))
    return json.loads(body)["data"]["accessToken"]


def place_order(token, retries=6):
    """下单，容忍重启后熔断器半开需要的冷却时间。"""
    last = ""
    for attempt in range(retries):
        status, headers, body = http(
            "POST",
            GATEWAY + "/api/orders",
            token=token,
            body={"items": [{"productId": 1001, "quantity": 1}]},
            headers={"X-Idempotency-Key": uuid.uuid4().hex},
        )
        if status == 200:
            payload = json.loads(body)["data"]
            return headers, payload
        last = "HTTP {} {}".format(status, body[:160])
        if attempt < retries - 1:
            print("  下单未成功（{}），12 秒后重试".format(last))
            time.sleep(12)
    raise SystemExit("下单失败: " + last)


def wait_trace(trace_id):
    """等到必需服务全部到齐。

    每个服务有独立的异步 reporter，span 是分批上报的；只判"非空"会在
    第一个服务到达时就返回，把正常的多服务 trace 误判成断链。
    """
    deadline = time.time() + TRACE_WAIT_SECONDS
    spans = []
    while time.time() < deadline:
        try:
            spans = get_json(ZIPKIN + "/api/v2/trace/" + trace_id)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                spans = []
            else:
                raise
        except (urllib.error.URLError, ConnectionError):
            # Zipkin 暂时不可用：当作"还没到"，继续等到超时
            spans = []
        services = {s.get("localEndpoint", {}).get("serviceName") for s in spans}
        if REQUIRED_SERVICES <= services:
            return spans
        time.sleep(1)
    return spans


def main():
    print("Zipkin: " + ZIPKIN)
    reachable, detail = preflight()
    if not reachable:
        bad("0 Zipkin 可达", "连不上 {}（{}）".format(ZIPKIN, detail))
        return
    token = login()

    headers, order = place_order(token)
    trace_id = headers.get("X-Trace-Id") or headers.get("x-trace-id") or ""
    if not trace_id:
        bad("A 下单响应头带 traceId", "缺 X-Trace-Id，入口没有建立 trace 上下文")
        return
    ok("A 下单响应头带 traceId", trace_id + " / " + order["orderNo"])

    spans = wait_trace(trace_id)
    if not spans:
        bad(
            "B Zipkin 能查到这条 trace",
            "{} 秒内 /api/v2/trace/{} 为空，上报链路可能断了（检查 "
            "management.tracing.export.zipkin.endpoint）".format(TRACE_WAIT_SECONDS, trace_id),
        )
        return
    ok("B Zipkin 能查到这条 trace", "{} 个 span".format(len(spans)))

    services = {s.get("localEndpoint", {}).get("serviceName") for s in spans}
    missing = REQUIRED_SERVICES - services
    if missing:
        bad("C 五方服务都在同一条 trace", "缺: " + ", ".join(sorted(missing)))
    else:
        ok("C 五方服务都在同一条 trace", "{} 个服务".format(len(services)))

    server_spans = {}
    for span in spans:
        svc = span.get("localEndpoint", {}).get("serviceName")
        if span.get("kind") == "SERVER":
            server_spans.setdefault(svc, []).append(span.get("name", ""))
        # 所有 span 的 traceId 必须与入口一致（防止被误接到别的 trace 上）
        if span.get("traceId") != trace_id:
            bad("D traceId 一致", "span {} 的 traceId 是 {}".format(span.get("name"), span.get("traceId")))
            return
    ok("D traceId 一致", "{} 个 span 同属 {}".format(len(spans), trace_id))

    for svc, path in DOWNSTREAM_SERVER_SPANS.items():
        names = server_spans.get(svc) or []
        hit = [n for n in names if path in n]
        if hit:
            ok("E {} 侧收到请求".format(svc), hit[0])
        else:
            bad("E {} 侧收到请求".format(svc), "没有 name 含 {} 的 SERVER span（现有: {}）".format(path, names))

    # order 侧的 Feign CLIENT span：证明"发出"这一半也有
    client_http = [
        s
        for s in spans
        if s.get("localEndpoint", {}).get("serviceName") == "yichen-order-service"
        and s.get("kind") == "CLIENT"
        and (s.get("name") or "").startswith("http ")
    ]
    if len(client_http) >= 3:
        ok("F order 侧有 Feign 客户端 span", "{} 个: {}".format(len(client_http), [s["name"] for s in client_http]))
    else:
        bad(
            "F order 侧有 Feign 客户端 span",
            "只有 {} 个（至少 3 个：查商品/扣库存/建支付）。缺 feign-micrometer 依赖时会是 0".format(len(client_http)),
        )


if __name__ == "__main__":
    main()
    passed = sum(1 for ok_flag, _ in results if ok_flag)
    total = len(results)
    print("\n结果: {}/{} 通过".format(passed, total))
    sys.exit(0 if passed == total else 1)