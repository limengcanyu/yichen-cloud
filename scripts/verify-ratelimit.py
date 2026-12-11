#!/usr/bin/env python3
"""网关限流验证：规则写死在代码里，一旦失效没有任何症状——请求全部 200，看起来"更健康"。

这正是它必须进 CI 的原因。`GatewayRateLimitConfiguration` 用 routeId 作资源名，
只要路由 id 改个名、或者 Sentinel 网关适配器升级后 resource mode 变了，规则就会静默失效。
没有断言的话，这种退化和"没开限流"在监控上完全一样。

要守的三件事：

1. auth 路由确实按 10 QPS 拦（登录是暴力破解入口，这条最该在）；
2. order 路由确实按 50 QPS 拦（阈值更松，用来证明"不是所有路由都恰好被拦"）；
3. 被拦时返回的是 429 + 统一错误体，不是 500、不是裸奔的默认页。

以及一件事后的恢复：限流是按秒的令牌桶，打完必须等到窗口恢复，否则后面的冒烟脚本
第一个请求就会撞在 429 上，看起来像鉴权坏了。

用法：
    python3 scripts/verify-ratelimit.py
"""

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter

GATEWAY = "http://127.0.0.1:8088"
LIMITED_MESSAGE = "触发网关限流"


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


def main():
    problems = []

    # 1. auth：40 并发打登录，10 QPS 的阈值下必然有一批被拒。
    # 并发数留了余量：CI runner 比本机慢，请求可能跨秒完成，跨秒越多放行越多。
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
        order_results = burst(100, lambda i: call("/api/orders?page=1&size=1", token=token))
        problems += check_limited("order 路由（阈值 50 QPS）", order_results, min_limited=5, max_passed=90)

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