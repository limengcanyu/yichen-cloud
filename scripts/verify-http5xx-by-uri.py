#!/usr/bin/env python3
"""让「5xx 说不出是哪个接口」这条告警在真实环境真响一次。

第九十一轮补了 `YichenHttp5xxByUri`，但只有 promtool 证明它算得对——promtool 里是输入序列，
真实环境里 `uri` 标签是不是路由模板、`application` 是不是服务名、`for` 到期之后标签还对不对，
一件都没验过。这个脚本用现成的 503 通路（下单响应预算调到 1ms）把它点起来：

A 基线：`/orders` 的 503 计数（可能是 0，取不到也算 0）；
B 把预算改成 1ms，按每分钟 15~20 个的节奏打单，直到触发或超时；结束时一定恢复 Nacos；
C 指标带着接口身份：order-service 上出现 `uri="/orders"` 的 503 计数，
  而同一次故障在网关侧记成 `uri="UNKNOWN"`——这正是规则要把 UNKNOWN 排除掉的原因；
D 规则在 Prometheus 进程里加载且健康；
E 告警真的 firing，且 labels 是 `application=yichen-order-service` + `uri=/orders`，
  不是 UNKNOWN、不是空；
F 预算恢复、5xx 停下后，告警在两分钟窗口滚过之后自己解除（不需要人点）。

节奏说明：`rate[2m] > 0.2` 至少要有 24 个失败落在两分钟里，`for: 1m` 再等一分钟，
所以脚本是"慢速持续打"而不是"瞬间打 100 个"——后者的 rate 会被窗口摊薄，永远到不了 firing。
这也顺带避开网关 20 QPS 的上限（打太快会有一半变成 429，进不了 order 的 503 计数）。

用法：
    python3 scripts/verify-http5xx-by-uri.py

需要：网关 8088、Nacos 8848、Prometheus 9090、order/payment/inventory 都在跑。
"""

import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GATEWAY = "http://127.0.0.1:8088"
NACOS = "http://127.0.0.1:8848"
PROM = "http://127.0.0.1:9090"
DATA_ID = "yichen-order-service.yaml"
GROUP = "YICHEN"
TENANT = "public"

ALERT = "YichenHttp5xxByUri"
APP = "yichen-order-service"
URI = "/orders"
RATE_THRESHOLD = 0.2
SEND_INTERVAL = 2.5  # 秒/个 → 24 个/分钟，稳稳高于 0.2/秒
FIRE_TIMEOUT = 480
RESOLVE_TIMEOUT = 240

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def http(method, url, body=None, token=None, timeout=20, raw=False):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, (text if raw else (json.loads(text) if text else None))
    except urllib.error.HTTPError as ex:
        text = ex.read().decode("utf-8")
        try:
            return ex.code, (text if raw else json.loads(text))
        except ValueError:
            return ex.code, (text if raw else {"message": text})


def login():
    for _ in range(10):
        st, body = http("POST", GATEWAY + "/api/auth/login",
                        {"username": "admin", "password": "admin123"})
        if st == 200 and body.get("data", {}).get("accessToken"):
            return body["data"]["accessToken"]
        time.sleep(1)
    return None


def read_config():
    q = urllib.parse.urlencode({"dataId": DATA_ID, "group": GROUP, "tenant": TENANT})
    try:
        with urllib.request.urlopen(NACOS + "/nacos/v1/cs/configs?" + q, timeout=10) as resp:
            return resp.read().decode("utf-8")
    except urllib.error.HTTPError:
        return None


def publish_config(content):
    form = urllib.parse.urlencode(
        {"dataId": DATA_ID, "group": GROUP, "tenant": TENANT, "type": "yaml", "content": content}
    )
    req = urllib.request.Request(NACOS + "/nacos/v1/cs/configs", data=form.encode("utf-8"), method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.read().decode("utf-8").strip()


DEFAULT_CONFIG = "yichen:\n  order:\n    timeout-minutes: 15\n"


def with_tight_budget(content):
    """把 create-budget 设成 1ms；没有这个键就补一行（Nacos 里这个 dataId 可能压根不存在）。"""
    if re.search(r"(?m)^\s+create-budget:", content):
        return re.sub(r"(?m)^\s+create-budget:.*$", "    create-budget: 1ms", content, count=1)
    return content.rstrip("\n") + "\n    create-budget: 1ms\n"


def query(expr):
    q = urllib.parse.urlencode({"query": expr})
    with urllib.request.urlopen(PROM + "/api/v1/query?" + q, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["data"]["result"] if data.get("status") == "success" else []


def counter(application, uri, status):
    expr = 'http_server_requests_seconds_count{{application="{}",uri="{}",status="{}"}}'.format(
        application, uri, status)
    rows = query(expr)
    return float(rows[0]["value"][1]) if rows else 0.0


def rate_of(application, uri):
    expr = ('sum(rate(http_server_requests_seconds_count{{application="{}",uri="{}",status=~"5.."}}[2m]))'
            .format(application, uri))
    rows = query(expr)
    return float(rows[0]["value"][1]) if rows else 0.0


def alert_state():
    """返回 (health, [firing 的 labels...])；规则没加载则 (None, [])。"""
    with urllib.request.urlopen(PROM + "/api/v1/rules", timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    for group in data["data"]["groups"]:
        for rule in group["rules"]:
            if rule.get("name") != ALERT:
                continue
            firing = [a["labels"] for a in rule.get("alerts", []) if a.get("state") == "firing"]
            return rule.get("health"), firing
    return None, []


def order(token, key):
    st, body = http("POST", GATEWAY + "/api/orders",
                    {"items": [{"productId": 1002, "quantity": 1}]}, token=token,
                    timeout=30)
    return st, body


def main():
    token = login()
    if not token:
        bad("登录", "10 次仍未拿到 token")
        return finish()

    # A 基线
    before = counter(APP, URI, "503")
    gw_before = counter("yichen-gateway", "UNKNOWN", "503")
    ok("A 基线", "/orders 503 计数={:.0f}，网关 UNKNOWN 503 计数={:.0f}".format(before, gw_before))

    original = read_config()
    tight = with_tight_budget(original or DEFAULT_CONFIG)
    fired = []
    sent = 0
    codes = {}
    deadline = time.time() + FIRE_TIMEOUT
    try:
        print("已把 create-budget 改成 1ms，按每 {:.1f} 秒 1 单的节奏打，最多 {:.0f} 秒…".format(
            SEND_INTERVAL, FIRE_TIMEOUT))
        publish_config(tight)
        time.sleep(4)  # 等配置推送到 order
        while time.time() < deadline:
            st, _body = order(token, "h5xx-{}-{}".format(int(time.time() * 1000), sent))
            sent += 1
            codes[st] = codes.get(st, 0) + 1
            if sent % 2 == 1:
                _health, fired = alert_state()
                if fired:
                    break
            time.sleep(SEND_INTERVAL)

        # B 造出来的确实是 503（不是 429/504）
        n503 = codes.get(503, 0)
        detail = "发了 {} 个请求：{}".format(sent, ", ".join("{}×{}".format(k, v) for k, v in sorted(codes.items())))
        (ok if n503 >= 24 else bad)("B 打出足够的 503", detail)

        # C 指标带着接口身份（order 侧是模板，网关侧是 UNKNOWN）
        def identity_ready():
            grown = counter(APP, URI, "503") - before
            return grown >= 24, grown

        start = time.time()
        grown = 0.0
        while time.time() - start < 90:
            good, grown = identity_ready()
            if good:
                break
            time.sleep(3)
        (ok if grown >= 24 else bad)(
            "C order 侧 503 带 uri=\"/orders\"", "计数 +{:.0f}（模板不是原始路径）".format(grown))

        gw_grown = counter("yichen-gateway", "UNKNOWN", "503") - gw_before
        print("· 网关侧同一次故障记成 uri=UNKNOWN，+{:.0f} 条——规则排除它，"
              "否则同一次故障会多叫一遍且说不出接口".format(gw_grown))

        # D 规则加载
        health, _fired = alert_state()
        if health is None:
            bad("D 规则已加载", "Prometheus 里找不到 {}".format(ALERT))
        else:
            (ok if health == "ok" else bad)("D 规则已加载且健康", "health={}".format(health))

        # E 告警身份
        _h, fired = alert_state()
        mine = [lb for lb in fired if lb.get("application") == APP and lb.get("uri") == URI]
        unknown = [lb for lb in fired if lb.get("uri") == "UNKNOWN"]
        if mine:
            ok("E 告警 firing 且指向接口", "{{application={}, uri={}}}".format(APP, URI))
        else:
            bad("E 告警 firing 且指向接口",
                "firing={}（没等到 {} + {}，rate 当前 {:.3f}/秒）".format(fired, APP, URI, rate_of(APP, URI)))
        if unknown:
            bad("E2 UNKNOWN 那条没被报警", "firing 里混进了 {}".format(unknown))
        else:
            ok("E2 UNKNOWN 那条没被报警", "firing 里只有接口模板，没有 uri=UNKNOWN")
    finally:
        publish_config(original if original is not None else DEFAULT_CONFIG)
        print("已恢复 Nacos 配置（不含 create-budget 或恢复原内容）")

    # F 自愈
    start = time.time()
    state_detail = "仍在 firing"
    while time.time() - start < RESOLVE_TIMEOUT:
        _h, still = alert_state()
        mine_still = [lb for lb in still if lb.get("application") == APP and lb.get("uri") == URI]
        if not mine_still:
            ok("F 5xx 停后告警自愈", "{:.0f} 秒后不再 firing（120 秒窗口滑走）".format(
                time.time() - start))
            break
        state_detail = "仍在 firing，rate={:.3f}/秒".format(rate_of(APP, URI))
        time.sleep(10)
    else:
        bad("F 5xx 停后告警自愈", state_detail)

    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    if failed:
        for _, name, detail in failed:
            print("  失败: {} — {}".format(name, detail))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
