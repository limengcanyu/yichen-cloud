#!/usr/bin/env python3
"""网关限流验证：规则写死在代码里，一旦失效没有任何症状——请求全部 200，看起来"更健康"。

这正是它必须进 CI 的原因。`GatewayRateLimitConfiguration` 用 routeId 作资源名，
只要路由 id 改个名、或者 Sentinel 网关适配器升级后 resource mode 变了，规则就会静默失效。
没有断言的话，这种退化和"没开限流"在监控上完全一样。

要守的四件事：

1. auth 路由确实按 10 QPS 拦（登录是暴力破解入口，这条最该在）；
2. order 路由确实按 50 QPS 拦（阈值更松，用来证明"不是所有路由都恰好被拦"）；
3. 被拦时返回的是 429 + 统一错误体，不是 500、不是裸奔的默认页；
4. 429 带得上"被限的是哪条路由"——Boot 自己那条指标 uri 是 UNKNOWN，只说得出"网关在限流"，
   说不出是撞库还是阈值太紧，所以身份由网关的 CountingBlockRequestHandler 自报。

第 4 项还兼一个守门职责：`SentinelSCGAutoConfiguration.init()` 会先收编我们的 handler、再用
`initFallback()` 覆盖掉（`fallback.mode=response` 时）。接管代码一旦被删，限流照样工作、429 照样
返回，只是身份又没了——只有这一项会红。

以及一件事后的恢复：限流是按秒的令牌桶，打完必须等到窗口恢复，否则后面的冒烟脚本
第一个请求就会撞在 429 上，看起来像鉴权坏了。

用法：
    python3 scripts/verify-ratelimit.py
"""

import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter

GATEWAY = "http://127.0.0.1:8088"
LIMITED_MESSAGE = "触发网关限流"
ROUTE_LABEL = re.compile(r'route="([^"]+)"')


def call(path, body=None, token=None, timeout=30):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(GATEWAY + path, data=data, method="POST" if body is not None else "GET")
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8")
    except Exception as e:  # noqa: BLE001
        return -1, str(e)


def burst(n, fn):
    out = []
    lock = threading.Lock()

    def worker(i):
        st, body = fn(i)
        with lock:
            out.append((st, body))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def login_until_ok(attempts=12):
    """登录本身也有 10 QPS 限流，前面刚打完一波的话要等窗口过去。"""
    for _ in range(attempts):
        st, body = call("/api/auth/login", {"username": "admin", "password": "admin123"})
        if st == 200:
            return json.loads(body)["data"]["accessToken"]
        time.sleep(0.5)
    return None


def check_limited(name, results, min_limited, max_passed):
    codes = Counter(r[0] for r in results)
    limited = codes.get(429, 0)
    passed = sum(v for k, v in codes.items() if k not in (429, -1))
    print(f"[{name}] 并发={len(results)} 状态分布={dict(codes)}")

    problems = []
    if limited < min_limited:
        problems.append(f"限流几乎没生效：429 只有 {limited} 个，期望至少 {min_limited}")
    if passed > max_passed:
        problems.append(f"放行过多：{passed} 个，恰好说明阈值没拦住，期望不超过 {max_passed}")

    for st, body in results:
        if st == 429:
            if LIMITED_MESSAGE not in body:
                problems.append(f"429 响应体不是网关配置的统一错误体：{body[:120]}")
            else:
                print(f"  429 响应体正确：{body[:90]}")
            break
    else:
        problems.append("没有出现 429，无法校验响应体")

    return problems


def warm_up(path, body=None, token=None, times=2):
    """开打之前先把这批路由焐热。

    网关容器刚起来时，头几个请求要付路由解析、负载均衡初始化的钱（实测冷启动第一批能慢到跨秒），
    100 并发就被摊到 2 秒以上、每秒都不到阈值——于是"限流没生效"，其实只是测的时候还没热。
    """
    for _ in range(times):
        call(path, body, token)


def check_rate_limit_identity():
    """429 必须说明白是哪条路由被限；counter 不存在 = 兜底处理器没接管。"""
    st, body = call("/actuator/prometheus", timeout=15)
    if st != 200:
        return [f"抓 /actuator/prometheus 失败（{st}）：无法验证 429 的路由身份"]

    routes = {}
    for line in body.splitlines():
        if not line.startswith("yichen_gateway_rate_limited_total{"):
            continue
        match = ROUTE_LABEL.search(line)
        if not match:
            continue
        try:
            value = float(line.rsplit(" ", 1)[1])
        except (IndexError, ValueError):
            continue
        routes[match.group(1)] = routes.get(match.group(1), 0.0) + value

    if not routes:
        return [
            "yichen_gateway_rate_limited_total 一条都没有：限流兜底处理器没接管，"
            "429 又成了没有身份的 UNKNOWN（见 docs/design/gateway-429-identity.md）"
        ]

    problems = []
    for route in ("yichen-auth", "yichen-order-service"):
        if routes.get(route, 0.0) <= 0:
            problems.append(f"route={route} 没有记账（实际 {routes}）：路由身份丢了")
        else:
            print(f"  route={route} 已记账 {routes[route]:.0f} 次")
    if routes.get("unknown", 0.0) > 0:
        problems.append(f"有 {routes['unknown']:.0f} 次限流归不到路由（route=unknown）：异常里取不到 routeId")
    return problems


def main():
    problems = []

    # 1. auth：40 并发打登录，10 QPS 的阈值下必然有一批被拒。
    # 并发数留了余量：CI runner 比本机慢，请求可能跨秒完成，跨秒越多放行越多。
    warm_up("/api/auth/login", {"username": "admin", "password": "bad"})
    auth_results = burst(40, lambda i: call("/api/auth/login", {"username": "admin", "password": "bad"}))
    problems += check_limited("auth 路由（阈值 10 QPS）", auth_results, min_limited=5, max_passed=30)

    # 2. 等令牌桶恢复，否则拿不到 token
    time.sleep(2)
    token = login_until_ok()
    if not token:
        problems.append("限流窗口过后仍拿不到 token，说明限流没恢复（或鉴权故障）")
    else:
        print("✓ 限流窗口恢复后可以正常登录")

        # 3. order：100 并发读订单列表，50 QPS 的阈值下应有一部分被拒
        time.sleep(1.5)
        # 压 200 而不是 100：100 个并发在本机要跑 1.4~2.2 秒，恰好卡在"每秒 50 个"的边界上，
        # 冷启动慢一点就一个 429 都测不出来（实测两次都是 0/100）。200 个即使摊到 3 秒，
        # 每秒也有 66 个过阈值，抖动落得进容差里。
        # 先打一轮不计分的热身 burst，把连接建立与 JIT 的钱先付掉。
        burst(100, lambda i: call("/api/orders?page=1&size=1", token=token))
        time.sleep(1.5)
        order_results = burst(200, lambda i: call("/api/orders?page=1&size=1", token=token))
        problems += check_limited("order 路由（阈值 50 QPS）", order_results, min_limited=30, max_passed=170)

    # 5. 两条路由都被打过之后，429 必须能说出自己是谁
    identity = check_rate_limit_identity()
    if identity:
        problems += identity
    else:
        print("✓ 429 带得上路由身份，counter 里两条路由都有记账")

    # 4. 收尾：后面的冒烟脚本要立刻登录，必须等到窗口干净
    time.sleep(2)
    st, _ = call("/api/auth/login", {"username": "admin", "password": "admin123"})
    if st != 200:
        problems.append(f"收尾登录失败（{st}），会给后续冒烟留雷")
    else:
        print("✓ 收尾登录正常，限流窗口已恢复")

    print()
    if problems:
        for p in problems:
            print("✗ " + p)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())