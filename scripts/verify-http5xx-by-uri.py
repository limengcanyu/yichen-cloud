#!/usr/bin/env python3
"""让「5xx 说不出是哪个接口」这条告警在真实环境真响一次。

第九十一轮补了 `YichenHttp5xxByUri`，但只有 promtool 证明它算得对——promtool 里是输入序列，
真实环境里 `uri` 标签是不是路由模板、`application` 是不是服务名、`for` 到期之后标签还对不对，
一件都没验过。这个脚本用现成的 503 通路（下单响应预算调到 1ms）把它点起来：

A 准备：在 9099 起一个干净的接收端（旧的直接接管，避免孤儿写错文件），并记下 `/orders` 的 503 基线；
B 把预算改成 1ms，按每分钟 15~20 个的节奏打单，直到触发或超时；结束时一定恢复 Nacos；
C 指标带着接口身份：order-service 上出现 `uri="/orders"` 的 503 计数，
  而同一次故障在网关侧记成 `uri="UNKNOWN"`——这正是规则要把 UNKNOWN 排除掉的原因；
D 规则在 Prometheus 进程里加载且健康；
E 告警真的 firing，且 labels 是 `application=yichen-order-service` + `uri=/orders`，
  不是 UNKNOWN、不是空；
F 预算恢复、5xx 停下后，告警在两分钟窗口滚过之后自己解除（不需要人点）；
G 接收端真的收到了这条告警（Alertmanager 的 group_wait / 路由都通）；
H 载荷里的文案已经渲染：`summary` 是「order-service 的 /orders 持续报 5xx」，
  `description` 里没有残留的 `{{ $value }}`——promtool 和 /api/v1/rules 都看不到这一层；
I 恢复后收到 `status=resolved` 的推送：转发器靠它把卡片关掉，没有这条，群里永远挂着红色；
J 解除载荷里的身份没丢：`application`/`uri` 还是真值（不是空、不是 UNKNOWN），
  `groupLabels` 也还带着服务名——序列消失了，告警对象不能跟着变成"未知"；
L 真实解除载荷过一遍适配器：标题带 `application`、正文「服务：」不是 `-`、`持续` 带口径——
  前面 A~K 验的都是 9099 上落盘的原始载荷，群里看到的却是适配器翻译出来的那段文字；
  拿真实载荷重放一次，才轮到"文案这一层"被真实数据证过。
K 解除载荷的 `endsAt - startsAt` 与"我们自己看着它响"的窗口吻合（±30 秒）——
  上一轮只证明了 `up == 0` 那类规则的时长是真值，`rate[2m] + for 1m` 这类由流量驱动的
  规则是另一套时间语义：实测打了 133 秒、载荷只写 60 秒（`startsAt` 要等 `for` 满足后
  才起算，`endsAt` 只等 24 个 503 滑出 120 秒窗口），拿"打了多久"当基准只会得到假红。

节奏说明：`rate[2m] > 0.2` 至少要有 24 个失败落在两分钟里，`for: 1m` 再等一分钟，
所以脚本是"慢速持续打"而不是"瞬间打 100 个"——后者的 rate 会被窗口摊薄，永远到不了 firing。
这也顺带避开网关 20 QPS 的上限（打太快会有一半变成 429，进不了 order 的 503 计数）。

用法：
    python3 scripts/verify-http5xx-by-uri.py

需要：网关 8088、Nacos 8848、Prometheus 9090、order/payment/inventory 都在跑。
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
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
SINK_PORT = int(os.environ.get("SINK_PORT", "9099"))
SINK_OUT = os.environ.get("SINK_OUT", "/tmp/yichen-alerts.jsonl")
SEND_INTERVAL = 2.5  # 秒/个 → 24 个/分钟，稳稳高于 0.2/秒
FIRE_TIMEOUT = 480
RESOLVE_TIMEOUT = 240

results = []
own_sink = []  # 本次起的接收端 pid，退出时清掉，别给后面的步骤留一个占着 9099 的孤儿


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


def sink_reply():
    """9099 上接收端的自述（pid / out）；没有接收端就返回 None。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:{}/".format(SINK_PORT), timeout=2) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001  连接被拒/超时都算"没有"
        return None


def ensure_sink():
    """保证 9099 上是本脚本的接收端，并把落盘文件清空。

    不图省事复用旧实例：旧实例可能写别的文件，断言会看错地方；
    而且它不会在本次退出时被清掉（第九十轮的孤儿就是这么来的）。
    """
    reply = sink_reply()
    if reply and reply.get("pid"):
        os.kill(int(reply["pid"]), 9)
        time.sleep(1)
    open(SINK_OUT, "w", encoding="utf-8").close()
    proc = subprocess.Popen(
        [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "alert-sink.py"),
         "--port", str(SINK_PORT), "--out", SINK_OUT],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # 端口被别人占着时，新进程会 EADDRINUSE 直接退出，而旧实例照样回 200——
    # 只看"有人应答"会拿旧实例的成功当自己的（第九十三轮 CI 就是这么假红的）。
    # 判据是应答的 pid 必须等于刚起的子进程。
    for _ in range(20):
        reply = sink_reply()
        if reply and reply.get("pid") == proc.pid:
            own_sink.append(proc.pid)
            return True
        if proc.poll() is not None:
            return False
        time.sleep(0.5)
    return False


def load_records():
    """读落盘的全部推送记录（Alertmanager 一次 POST 一条记录，alerts 数组可能有多条告警）。"""
    records = []
    try:
        with open(SINK_OUT, encoding="utf-8") as fp:
            for line in fp:
                line = line.strip()
                if line:
                    records.append(json.loads(line))
    except FileNotFoundError:
        pass
    return records


def find_pushed(records, status):
    """在推送记录里找本规则的这条告警，返回 (alert, 所在记录条数, 所在记录)。"""
    for record in records:
        alerts = record.get("payload", {}).get("alerts", [])
        for alert in alerts:
            labels = alert.get("labels", {})
            if (labels.get("alertname") == ALERT and labels.get("application") == APP
                    and labels.get("uri") == URI and alert.get("status") == status):
                return alert, len(alerts), record
    return None, 0, {}


def _parse_ts(value):
    """载荷里的时间戳：`2026-12-21T02:11:33.123Z` / 带偏移的变体，取不到就 None。"""
    text = str(value or "").strip()
    if not text or text.startswith("0001-"):
        return None
    text = text.replace("Z", "").replace("z", "")
    for size, fmt in ((len(text), "%Y-%m-%dT%H:%M:%S.%f"), (19, "%Y-%m-%dT%H:%M:%S"),
                      (16, "%Y-%m-%dT%H:%M")):
        try:
            return datetime.strptime(text[:size], fmt)
        except ValueError:
            continue
    return None


def adapter_page(record, port=9100, log="/tmp/yichen-h5xx-adapter.log", timeout=15):
    """把落盘的真实载荷原样喂给适配器，返回它渲染出的那一页文本。

    适配器 dry-run 的 HTTP 响应只有前 200 个字符，整页文字只在 `--verbose` 的 stdout 里，
    所以这里跟 verify-alert-span.py 一样：起进程、看日志、按"页"切。
    """
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "alert-forward.py")
    busy = subprocess.run(["lsof", "-nP", "-iTCP:{}".format(port), "-sTCP:LISTEN", "-t"],
                          capture_output=True, text=True).stdout.split()
    for pid in busy:
        try:
            os.kill(int(pid), 9)
        except (OSError, ValueError):
            pass
    try:
        os.remove(log)
    except OSError:
        pass
    proc = subprocess.Popen([sys.executable, script, "--port", str(port), "--dry-run", "--verbose",
                             "--feishu", "http://127.0.0.1:9/none"],
                            stdout=open(log, "w", encoding="utf-8"), stderr=subprocess.STDOUT)
    try:
        for _ in range(20):
            time.sleep(0.5)
            if _port_alive(port):
                break
        else:
            return ""  # 适配器没起来：让 L 报"重放不出文案"，别在这儿抛栈
        http("POST", "http://127.0.0.1:{}/alert".format(port), record.get("payload", {}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            page = _last_page(log)
            if page:
                return page
            time.sleep(0.5)
        return ""
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


def _port_alive(port):
    try:
        st, _body = http("GET", "http://127.0.0.1:{}/".format(port), timeout=2)
    except (urllib.error.URLError, OSError):
        return False
    return st == 200


def _last_page(log):
    """日志里最后一块以 `【` 开头的整页文字（到下一个 `[forward]` 行为止）。"""
    try:
        lines = open(log, encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        return ""
    blocks, cur = [], None
    for line in lines:
        if line.startswith("【"):
            if cur:
                blocks.append(cur)
            cur = [line]
            continue
        if line.startswith("[forward]"):
            if cur:
                blocks.append(cur)
            cur = None
            continue
        if cur is not None:
            cur.append(line)
    if cur:
        blocks.append(cur)
    return "\n".join(blocks[-1]) if blocks else ""


def _span_seconds(page):
    """把「持续：1 分 15 秒（从开始响算起，不含判定等待）」翻成秒。

    只取「（」之前那段：口径说明里不放数字，但解析不该依赖这一点。
    """
    match = re.search(r"^持续：(.+)$", page, re.M)
    if not match:
        return None
    parts = re.findall(r"(\d+)\s*(天|小时|分|秒)", match.group(1).split("（")[0])
    if not parts:
        return None
    unit = {"天": 86400, "小时": 3600, "分": 60, "秒": 1}
    return sum(int(num) * unit[name] for num, name in parts)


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

    # A 准备：接收端 + 基线
    if not ensure_sink():
        bad("A 准备", "接收端 {} 端口起不来".format(SINK_PORT))
        return finish()
    before = counter(APP, URI, "503")
    gw_before = counter("yichen-gateway", "UNKNOWN", "503")
    ok("A 准备", "接收端就绪（:{} → {}）；/orders 503 计数={:.0f}，网关 UNKNOWN 503 计数={:.0f}"
       .format(SINK_PORT, SINK_OUT, before, gw_before))

    original = read_config()
    tight = with_tight_budget(original or DEFAULT_CONFIG)
    fired = []
    sent = 0
    codes = {}
    t_first = None   # 第一个 503 打出去的时刻
    t_last = None    # 停止制造的的时刻（配置恢复）
    t_fired = None   # 我们第一次在 Prometheus 里看到它 firing
    t_gone = None    # 我们第一次看到它不再 firing
    deadline = time.time() + FIRE_TIMEOUT
    try:
        print("已把 create-budget 改成 1ms，按每 {:.1f} 秒 1 单的节奏打，最多 {:.0f} 秒…".format(
            SEND_INTERVAL, FIRE_TIMEOUT))
        publish_config(tight)
        time.sleep(4)  # 等配置推送到 order
        while time.time() < deadline:
            st, _body = order(token, "h5xx-{}-{}".format(int(time.time() * 1000), sent))
            sent += 1
            if t_first is None:
                t_first = time.time()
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
            t_fired = time.time()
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
        t_last = time.time()
        print("已恢复 Nacos 配置（不含 create-budget 或恢复原内容）")

    # F 自愈
    start = time.time()
    state_detail = "仍在 firing"
    while time.time() - start < RESOLVE_TIMEOUT:
        _h, still = alert_state()
        mine_still = [lb for lb in still if lb.get("application") == APP and lb.get("uri") == URI]
        if not mine_still:
            t_gone = time.time()
            ok("F 5xx 停后告警自愈", "{:.0f} 秒后不再 firing（120 秒窗口滑走）".format(
                time.time() - start))
            break
        state_detail = "仍在 firing，rate={:.3f}/秒".format(rate_of(APP, URI))
        time.sleep(10)
    else:
        bad("F 5xx 停后告警自愈", state_detail)

    # G~I 载荷：promtool 和 /api/v1/rules 都看不到"推出去长什么样"
    deadline = time.time() + 90
    pushed, batch = None, 0
    while time.time() < deadline:
        pushed, batch, _rec = find_pushed(load_records(), "firing")
        if pushed:
            break
        time.sleep(3)
    if pushed:
        ok("G 接收端收到了 firing 载荷", "同一次 POST 里有 {} 条告警（group_by: 规则 + 服务）".format(batch))
    else:
        bad("G 接收端收到了 firing 载荷", "90 秒内没等到 {} 的推送".format(ALERT))

    if pushed:
        ann = pushed.get("annotations", {})
        labels = pushed.get("labels", {})
        summary = ann.get("summary", "")
        desc = ann.get("description", "")
        problems = []
        if summary != "{} 的 {} 持续报 5xx".format(APP, URI):
            problems.append("summary 渲染成了 {!r}".format(summary))
        if "{{" in desc or "$value" in desc:
            problems.append("description 里还有模板占位符：{!r}".format(desc[:60]))
        if "个 5xx" not in desc:
            problems.append("description 没带上数值：{!r}".format(desc[:60]))
        for key, want in (("severity", "warning"), ("application", APP), ("uri", URI)):
            if labels.get(key) != want:
                problems.append("label {}={!r}".format(key, labels.get(key)))
        if problems:
            bad("H 文案与标签都已渲染", "；".join(problems))
        else:
            ok("H 文案与标签都已渲染", "summary={!r}，description 无占位符".format(summary))
    else:
        bad("H 文案与标签都已渲染", "G 没通过，跳过")

    # I 解除通知：send_resolved=true，转发器靠它关掉卡片
    deadline = time.time() + 120
    resolved, batch, resolved_rec = None, 0, {}
    while time.time() < deadline:
        resolved, batch, resolved_rec = find_pushed(load_records(), "resolved")
        if resolved:
            break
        time.sleep(3)
    if resolved:
        ok("I 解除通知也到了接收端", "status=resolved，endsAt={}".format(resolved.get("endsAt", "?")))
    else:
        bad("I 解除通知也到了接收端", "120 秒内没等到 resolved（send_resolved 是不是被关了？）")

    # J 解除载荷里的身份：Prometheus 那边序列已经没了，AM 手里只剩上次的 labels——
    # 这几行是"值班的人能不能认出这是哪个服务的哪个接口"的全部依据。
    if resolved:
        labels = resolved.get("labels", {}) or {}
        group_labels = (resolved_rec.get("payload", {}) or {}).get("groupLabels", {}) or {}
        problems = []
        for source, bag in (("labels", labels), ("groupLabels", group_labels)):
            if bag.get("application") != APP:
                problems.append("{} 的 application={!r}".format(source, bag.get("application")))
        if labels.get("uri") != URI:
            problems.append("labels 的 uri={!r}".format(labels.get("uri")))
        if labels.get("uri") == "UNKNOWN":
            problems.append("解除载荷里混进了 uri=UNKNOWN，同一次故障会被当成两个接口")
        started = _parse_ts(resolved.get("startsAt"))
        ended = _parse_ts(resolved.get("endsAt"))
        if not started or not ended:
            problems.append("startsAt/endsAt 不是真值：{!r} / {!r}".format(
                resolved.get("startsAt"), resolved.get("endsAt")))
        elif ended <= started:
            problems.append("endsAt 不晚于 startsAt：{} → {}".format(started, ended))
        if problems:
            bad("J 解除载荷还认得出是哪个服务哪个接口", "；".join(problems))
        else:
            ok("J 解除载荷还认得出是哪个服务哪个接口",
               "labels 与 groupLabels 都带 application={}、uri={}".format(APP, URI))
    else:
        bad("J 解除载荷还认得出是哪个服务哪个接口", "I 没通过，跳过")

    # K 时长：`rate[2m] + for 1m` 这条规则和 `up == 0` 不是一套时间语义。
    # 基准不能用"打了多久"：实测打了 133 秒、载荷只写 60 秒——startsAt 要等到 `for: 1m`
    # 满足后才起算，endsAt 又只等 24 个 503 滑出 120 秒窗口（24 × 2.5 秒 = 60 秒），
    # 两头都不是"你开始打/停止打"的时刻。能拿来独立对照的只有我们自己的两次观测：
    # 第一次在 Prometheus 里看到 firing、第一次看到它消失。
    if resolved:
        started = _parse_ts(resolved.get("startsAt"))
        ended = _parse_ts(resolved.get("endsAt"))
        watched = int(t_gone - t_fired) if (t_fired and t_gone) else None
        if not started or not ended or not watched:
            bad("K 持续时长与亲眼看到的响铃窗口吻合",
                "缺数据：startsAt={}，endsAt={}，观测窗口={}".format(started, ended, watched))
        else:
            span = int((ended - started).total_seconds())
            traffic = int(t_last - t_first) if (t_first and t_last) else 0
            if abs(span - watched) <= 30:
                ok("K 持续时长与亲眼看到的响铃窗口吻合",
                   "载荷 {} 秒，我们看着它响了 {} 秒（差 {} 秒 ≤ 30）；旁证：这轮打了 {} 秒流量——"
                   "两者本来就不同，`持续` 只算真的在响的那段".format(
                       span, watched, abs(span - watched), traffic))
            else:
                bad("K 持续时长与亲眼看到的响铃窗口吻合",
                    "载荷 {} 秒，我们看着它响了 {} 秒，差 {} 秒——这个数不是从载荷算出来的？".format(
                        span, watched, abs(span - watched)))
    else:
        bad("K 持续时长与亲眼看到的响铃窗口吻合", "I 没通过，跳过")

    # L 真实载荷 → 群文案：A~K 验的都是 9099 上落盘的原始 JSON，群里看到的是适配器翻译的那段字。
    # 把这条真实记录原样重放给它，标题、正文、时长三处都得撑得住——合成载荷证明不了这一层，
    # 因为合成载荷的 groupLabels / annotations 是我们自己按理想形态拼的。
    if resolved:
        page = adapter_page(resolved_rec)
        head = page.splitlines()[0] if page else ""
        problems = []
        if not page:
            problems.append("适配器没渲染出任何一页（:9100 起不来或没收到）")
        else:
            if "【告警恢复】" not in head:
                problems.append("头行不是解除页：{!r}".format(head))
            if "application={}".format(APP) not in head:
                problems.append("标题里没有 application={}：{!r}".format(APP, head))
            if "uri=" in head:
                problems.append("标题把 uri 也拼上了，group_by 里没有它：{!r}".format(head))
            if "服务：{}".format(APP) not in page:
                problems.append("正文「服务：」不是 {}（labels 没带过去？）".format(APP))
            started = _parse_ts(resolved.get("startsAt"))
            ended = _parse_ts(resolved.get("endsAt"))
            span = int((ended - started).total_seconds()) if (started and ended) else None
            shown = _span_seconds(page)
            if span is None or shown is None:
                problems.append("正文里没有能解析的「持续：」（实际 {!r}）".format(
                    [ln for ln in page.splitlines() if ln.startswith("持续：")]))
            elif shown != span:
                problems.append("「持续」是 {} 秒，载荷算出来是 {} 秒".format(shown, span))
            if "不含判定等待" not in page:
                problems.append("「持续」后面没有口径说明")
            if "{{" in page or "$value" in page:
                problems.append("文案里还有模板占位符：{!r}".format(page[:60]))
        if problems:
            bad("L 真实解除载荷翻出来的群文案是对的", "；".join(problems))
        else:
            ok("L 真实解除载荷翻出来的群文案是对的",
               "头行「{}」；正文带「服务：{}」与「持续：{} 秒」".format(head, APP, shown))
    else:
        bad("L 真实解除载荷翻出来的群文案是对的", "I 没通过，跳过")

    return finish()


def finish():
    busy = subprocess.run(["lsof", "-nP", "-iTCP:9100", "-sTCP:LISTEN", "-t"],
                          capture_output=True, text=True).stdout.split()
    for pid in busy:  # L 起的适配器；正常路径已经 kill 过，这里只兜异常
        try:
            os.kill(int(pid), 9)
        except (OSError, ValueError):
            pass
    for pid in own_sink:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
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
