#!/usr/bin/env python3
"""群机器人那一层：适配器翻译得对不对、投递失败会不会报错。

链路是 `Prometheus → Alertmanager → scripts/alert-forward.py:9100 → 飞书/钉钉`。
前两段已经有实跑证据（`verify-alert-delivery.py` 数落盘、`verify-alert-grouping.py` 数分页），
**最后一段一直只是读代码**：

- 翻译出来的文案里，`summary`/`description` 有没有真的进去，还是只剩规则名；
- 两条告警一起推的时候，是不是只渲染了第一条（第八十四轮踩过这类"只取 [0]"）；
- 开了签名校验的机器人，`timestamp`/`sign` 到底有没有带上、算得对不对；
- 最关键的一条：**投递失败时返回 502 还是 200**——返回 200 就等于告诉 Alertmanager
  "已送达"，它会心安理得地丢掉这条告警。

这个脚本在本地起一个假机器人（:9200）和两个适配器（:9100 正常、:9101 指向死端口），
十三项断言：

A 适配器就绪：`GET /` 认得自己配了飞书渠道；
B 两条告警一起推 → 只发一条消息，**两条都在**，文案无 `{{`/`None`，条数写对；
C 签名：请求 URL 带 `timestamp` 与 `sign`，且 `sign` 与本地重算一致；
D 恢复通知：`status=resolved` 的标题是「告警恢复」、图标 🟢，不是还挂着 🔴；
E 投递失败：指向没人监听的端口时，适配器回 **502**（Alertmanager 据此重试，不静默丢）；
F 钉钉分支：markdown 标题/分节/加粗都在，两条告警不丢；
G 钉钉加签：毫秒时间戳 + sign 可重算（老版本压根没带 sign，配了加签的机器人回 310000）；
H `--dry-run`：接口回 200 但机器人侧新增 0 条，别嘴上说 dry 手上照发。
I 缺字段兜底：只有 alertname+status 的告警也要渲染成「实例：-　服务：-」，不抛异常、不打印 None；
J 截断提示：Alertmanager 配 `max_alerts: 2` 时 5 条只推 2 条、另 3 条记在 `truncatedAlerts`
  里——文案必须写「另有 3 条超出上限未列出」，否则值班的以为只有 2 条在响；
K 一条坏条目不拖垮整批：`alerts` 里混进一个字符串，同批另外两条仍要完整渲染、接口仍回 200；
L 内容不能伪造结构：注解里带 `\n\n---\n\n`、`\n## 标题`、`\n> 另有 99 条…` 时，
  分节符数量必须还是 `条数-1`，伪造的标题/截断提示不能出现在行首；
M 一页 100 条不顶穿长度上限：唯一不设条数只留字符预算时，钉钉 markdown 必须
  ≤ 5000 字符（官方上限），并写明"还有 N 条未展开"。

用法：
    python3 scripts/verify-alert-forward.py

需要：9100~9104、9200、9202 七个端口空闲。
"""

import atexit
import base64
import hashlib
import hmac
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# 可用 FORWARD 指向副本，负向验证时改副本、不动真文件
FORWARD = os.environ.get("FORWARD", os.path.join(SCRIPT_DIR, "alert-forward.py"))
GOOD_PORT = int(os.environ.get("FORWARD_PORT", "9100"))
DEAD_PORT = int(os.environ.get("FORWARD_DEAD_PORT", "9101"))
BOT_PORT = int(os.environ.get("BOT_PORT", "9200"))
DEAD_BOT_PORT = int(os.environ.get("DEAD_BOT_PORT", "9201"))
DING_PORT = int(os.environ.get("DING_PORT", "9102"))
DING_BOT_PORT = int(os.environ.get("DING_BOT_PORT", "9202"))
DRY_PORT = int(os.environ.get("DRY_PORT", "9103"))
BUDGET_PORT = int(os.environ.get("BUDGET_PORT", "9104"))
SECRET = "yichen-test-secret"
DING_SECRET = "ding-test-secret"

results = []
bot_hits = []  # 假机器人收到的请求：(path, body)
children = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def info(text):
    print("[INFO] {}".format(text))


class BotHandler(BaseHTTPRequestHandler):
    """假装成飞书/钉钉：记下别人发来的东西，回一个它认的 JSON。"""

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"_raw": raw.decode(errors="replace")}
        bot_hits.append((self.path, body))
        resp = json.dumps({"code": 0, "msg": "success"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(resp)

    def log_message(self, *args):
        pass


def start_bot(port):
    server = ThreadingHTTPServer(("127.0.0.1", port), BotHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def port_free(port):
    """能不能绑上。用 bind 而不是 connect：没人监听的端口 connect 也会立刻失败，
    和"被占"分不开。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def who_holds(port):
    """谁占着这个端口。两个平台的工具都试一遍，取到就返回，取不到说取不到——
    绝不猜。上一版失败只写一句"端口被占？"，问号最后落在人身上。"""
    for cmd in (["lsof", "-nP", "-iTCP:{}".format(port), "-sTCP:LISTEN"],
                ["ss", "-lptn", "sport = :{}".format(port)]):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        lines = [ln for ln in out.splitlines()[1:] if ln.strip()]
        if lines:
            return " / ".join(lines[:2])
    return "（问不到占用者：lsof 与 ss 都没给出结果）"


def require_free(ports):
    """开工先把要用的端口清一遍。第 29 步在 CI 上 3 秒就红了（564944d 那次）：
    只有一句"9100 上的适配器起不来（端口被占？）"，占的是哪个端口、谁占的、
    适配器自己为什么退出，全要人去猜。端口不清场时后面每一条断言都在看别的东西。"""
    held = [p for p in ports if not port_free(p)]
    if not held:
        ok("A0 端口预检", "{} 都空闲——这一轮的断言看的是自己的进程".format(
            ", ".join(str(p) for p in ports)))
        return True
    bad("A0 端口预检", "这些端口已被占用：{}".format(", ".join(str(p) for p in held)))
    for p in held:
        print("       :{} 被 {} 占着".format(p, who_holds(p)))
    print("       先清掉它们再跑；否则这一轮的断言看的都是别人的进程。")
    return False


def http(method, url, body=None, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode(errors="replace")


def tail_of(path, lines=8):
    try:
        with open(path, encoding="utf-8", errors="replace") as fp:
            return " | ".join([ln.rstrip() for ln in fp.read().splitlines()[-lines:]]) or "(空)"
    except OSError:
        return "(读不到 {})".format(path)


def start_forward(port, *channel_args):
    # stdout/stderr 不再丢进 DEVNULL：适配器起不来时要能看到它自己说了什么。
    # 150 的 CI 首跑（第 29 步 3 秒红）就是"进程退了，原因没人看见"，只剩一句猜测。
    logpath = "/tmp/verify-forward-{}.log".format(port)
    proc = subprocess.Popen(
        [sys.executable, FORWARD, "--port", str(port)] + list(channel_args),
        stdout=open(logpath, "w"), stderr=subprocess.STDOUT)
    children.append(proc)
    for _ in range(20):
        try:
            status, body = http("GET", "http://127.0.0.1:{}/".format(port), timeout=2)
            if status == 200 and "feishu" in body:
                return proc
        except Exception:  # noqa: BLE001  还没起
            time.sleep(0.5)
    return proc


def payload(status, alerts):
    return {"version": "4", "status": status, "receiver": "local-sink",
            "groupLabels": {"alertname": alerts[0]["labels"]["alertname"]},
            "alerts": alerts}


def alert(name, application, summary, description=None, status="firing", **labels):
    body = {
        "status": status,
        "labels": dict(labels, alertname=name, application=application, severity="warning"),
        "annotations": {"summary": summary},
        "startsAt": "2026-12-19T09:30:00.000Z",
        "endsAt": "0001-01-01T00:00:00Z",
    }
    if description:
        body["annotations"]["description"] = description
    body["status"] = status
    return body


def dingtalk_sign(secret, timestamp_ms):
    """独立实现一遍，不复用被测代码：stringToSign = ts + "\\n" + secret，secret 当 key。"""
    digest = hmac.new(secret.encode(), "{}\n{}".format(timestamp_ms, secret).encode(),
                     digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def last_text():
    """最后一次投递里飞书 text 消息的正文。"""
    if not bot_hits:
        return None, None
    path, body = bot_hits[-1]
    return path, body.get("content", {}).get("text")


def main():
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: (cleanup_children(), sys.exit(0)))
    # 先清场：端口被占时下面每一条断言都在看别人的进程（第 29 步在 CI 上 3 秒红过一次）
    if not require_free([GOOD_PORT, DEAD_PORT, DING_PORT, DRY_PORT, BUDGET_PORT,
                         BOT_PORT, DING_BOT_PORT]):
        return finish()
    start_bot(BOT_PORT)
    forward = start_forward(GOOD_PORT, "--feishu", "http://127.0.0.1:{}/hook".format(BOT_PORT),
                            "--feishu-secret", SECRET)
    if forward.poll() is not None:
        bad("A 适配器就绪", "9100 上的适配器起不来（退出码 {}，日志 /tmp/verify-forward-{}.log 尾部：{}）".format(
            forward.returncode, GOOD_PORT, tail_of("/tmp/verify-forward-{}.log".format(GOOD_PORT))))
        return finish()
    ok("A 适配器就绪", "GET :{} 认得飞书渠道".format(GOOD_PORT))

    # B 两条告警一起推：文案里两条都得在，不能只渲染第一条
    two = payload("firing", [
        alert("YichenProbeForwardA", "yichen-order-service", "order 的 /orders 持续报 5xx",
              "近 2 分钟该接口每秒 0.42 个 5xx", uri="/orders"),
        alert("YichenProbeForwardB", "yichen-payment-service", "payment 有悬着的退款单",
              "未结算退款 3 笔", severity="critical"),
    ])
    status, body = http("POST", "http://127.0.0.1:{}/alert".format(GOOD_PORT), two)
    path, text = last_text()
    problems = []
    if status != 200:
        problems.append("适配器回了 HTTP {}".format(status))
    if text is None:
        problems.append("假机器人没收到任何推送")
    else:
        for must in ("共 2 条", "YichenProbeForwardA", "YichenProbeForwardB",
                     "order 的 /orders 持续报 5xx", "payment 有悬着的退款单",
                     "未结算退款 3 笔"):
            if must not in text:
                problems.append("文案里缺 {!r}".format(must))
        for forbidden in ("{{", "$value", "None", "**"):
            if forbidden in text:
                problems.append("文案里出现了 {!r}".format(forbidden))
    if problems:
        bad("B 两条告警都在文案里", "；".join(problems))
    else:
        ok("B 两条告警都在文案里", "一条消息 {} 行，两条的概要/详情都在，且无占位符".format(
            text.count("\n") + 1))

    # C 签名：timestamp 与 sign 都要带上，且 sign 与本地重算一致
    if path is None:
        bad("C 飞书签名算得对", "没有请求可查")
    else:
        query = urllib.parse.urlparse(path).query
        params = dict(urllib.parse.parse_qsl(query))
        ts, sign = params.get("timestamp"), params.get("sign")
        expect = ""
        if ts:
            key = "{}\n{}".format(ts, SECRET).encode()
            expect = base64.b64encode(
                hmac.new(key, b"", digestmod=hashlib.sha256).digest()).decode()
        if not ts or not sign:
            bad("C 飞书签名算得对", "URL 里缺 timestamp/sign：{!r}".format(path))
        elif sign != expect:
            bad("C 飞书签名算得对", "sign 对不上（期望 {} 实际 {}）".format(expect[:12], sign[:12]))
        else:
            ok("C 飞书签名算得对", "timestamp={}，sign 与 HMAC-SHA256(ts\\nsecret) 一致".format(ts))

    # D 恢复通知：标题与图标都要换
    resolved = payload("resolved", [
        alert("YichenProbeForwardA", "yichen-order-service", "order 的 /orders 持续报 5xx",
              status="resolved", uri="/orders"),
    ])
    http("POST", "http://127.0.0.1:{}/alert".format(GOOD_PORT), resolved)
    _path, text = last_text()
    if text and "【告警恢复】共 1 条" in text and "🟢" in text and "🔴" not in text:
        ok("D 恢复通知换了标题与图标", "「{}」".format(text.splitlines()[0]))
    else:
        bad("D 恢复通知换了标题与图标", "文案开头是 {}".format((text or "")[:40]))

    # E 投递失败必须报 502：回 200 的话 Alertmanager 以为送达，这条告警就没了
    # DEAD_BOT_PORT 上故意不起任何服务——连接被拒就是最真实的"机器人地址抽风"
    dead_forward = start_forward(DEAD_PORT, "--feishu", "http://127.0.0.1:{}/hook".format(DEAD_BOT_PORT),
                                 "--feishu-secret", SECRET)
    if dead_forward.poll() is not None:
        bad("E 投递失败要报 502", "9101 上的适配器起不来")
    else:
        try:
            status, body = http("POST", "http://127.0.0.1:{}/alert".format(DEAD_PORT),
                                payload("firing", [alert("YichenProbeForwardC", "yichen-user-service",
                                                         "user 服务异常")]))
        except urllib.error.HTTPError as exc:
            status, body = exc.code, exc.read().decode(errors="replace")
        if status == 502 and "delivered" in body:
            ok("E 投递失败要报 502", "适配器回 502 并写明原因（Alertmanager 会重试）")
        else:
            bad("E 投递失败要报 502", "回了 HTTP {}：{}".format(status, body[:80]))

    # I 缺字段兜底：真实规则里 description 是可选的，标签也可能只有 alertname。
    #    要求是"少一行"而不是"报错"——整个 handler 抛异常会回 500，Alertmanager 会一直重试同一页。
    bare = {"status": "firing", "labels": {"alertname": "YichenProbeBare"}, "annotations": {},
            "startsAt": "2026-12-19T09:30:00.000Z"}
    try:
        status, body = http("POST", "http://127.0.0.1:{}/alert".format(GOOD_PORT),
                            {"version": "4", "status": "firing", "alerts": [bare]})
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read().decode(errors="replace")
    except Exception as exc:  # noqa: BLE001  适配器崩了会直接断连
        status, body = "无响应", repr(exc)
    _path, text = last_text()
    problems = []
    if status != 200:
        problems.append("适配器回了 HTTP {}".format(status))
    if not text:
        problems.append("机器人没收到推送")
    else:
        if "YichenProbeBare" not in text:
            problems.append("告警名没渲染出来")
        if "实例：-" not in text or "服务：-" not in text:
            problems.append("缺字段没落到 -：{!r}".format(text[:80]))
        if "None" in text:
            problems.append("文案里出现了 None")
        if "概要：" in text or "详情：" in text:
            problems.append("没有的注解凭空补了一行")
    if problems:
        bad("I 缺字段兜底", "；".join(problems))
    else:
        ok("I 缺字段兜底", "只有 alertname 时渲染成「实例：-　服务：-」，注解行直接不出现")

    # K 坏条目不拖垮整批：中间塞一个字符串（模拟上游中间件改坏 alerts 数组）
    mixed = {"version": "4", "status": "firing", "alerts": [
        alert("YichenProbeMixedHead", "yichen-order-service", "前一条"),
        "这不是一条告警",
        alert("YichenProbeMixedTail", "yichen-order-service", "后一条"),
    ]}
    try:
        status, body = http("POST", "http://127.0.0.1:{}/alert".format(GOOD_PORT), mixed)
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read().decode(errors="replace")
    except Exception as exc:  # noqa: BLE001  适配器没回响应就直接断连，也算"整批被拖死"
        status, body = "无响应", repr(exc)
    _path, text = last_text()
    problems = []
    if status != 200:
        problems.append("适配器回了 HTTP {}（整批被一条坏数据拖死）".format(status))
    if not text:
        problems.append("机器人没收到推送")
    else:
        for must in ("YichenProbeMixedHead", "YichenProbeMixedTail", "无法解析的告警条目"):
            if must not in text:
                problems.append("文案里缺 {!r}".format(must))
    if problems:
        bad("K 坏条目不拖垮整批", "；".join(problems))
    else:
        ok("K 坏条目不拖垮整批", "坏条目占位一行，前后两条照常渲染，接口仍回 200")

    # F 钉钉分支：markdown 才有换行与加粗，条目之间用 --- 分隔，两条都得在
    start_bot(DING_BOT_PORT)
    ding = start_forward(DING_PORT, "--dingtalk", "http://127.0.0.1:{}/hook".format(DING_BOT_PORT),
                         "--dingtalk-secret", DING_SECRET)
    if ding.poll() is not None:
        bad("F 钉钉 markdown 文案", "{} 上的适配器起不来".format(DING_PORT))
        return finish()
    http("POST", "http://127.0.0.1:{}/alert".format(DING_PORT), two)
    ding_path, ding_body = bot_hits[-1] if bot_hits else (None, {})
    markdown = ding_body.get("markdown", {})
    text = markdown.get("text", "")
    problems = []
    if ding_body.get("msgtype") != "markdown":
        problems.append("msgtype={!r}".format(ding_body.get("msgtype")))
    # 钉钉的 title 只用于会话列表预览，条数在正文的 `## 告警触发（2 条）` 里；
    # 这里断言状态与项目名都在，别把"标题没写条数"当缺陷——那是我的断言写宽了。
    if "告警触发" not in markdown.get("title", "") or "yichen-cloud" not in markdown.get("title", ""):
        problems.append("title={!r}".format(markdown.get("title")))
    for must in ("## 告警触发（2 条）", "YichenProbeForwardA", "YichenProbeForwardB", "---"):
        if must not in text:
            problems.append("正文里缺 {!r}".format(must))
    if "**" not in text:
        problems.append("没有加粗（钉钉是 markdown，应该有 **）")
    if problems:
        bad("F 钉钉 markdown 文案", "；".join(problems))
    else:
        ok("F 钉钉 markdown 文案", "msgtype=markdown，正文## 告警触发（2 条），两条都在且分节")

    # G 钉钉加签：毫秒时间戳 + sign 可重算（老版本完全没带 sign，配了加签的机器人会回 310000）
    if not ding_path:
        bad("G 钉钉加签", "没有请求可查")
    else:
        params = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(ding_path).query))
        ts, sign = params.get("timestamp"), params.get("sign")
        expect = dingtalk_sign(DING_SECRET, ts) if ts else ""
        if not ts or not sign:
            bad("G 钉钉加签", "URL 里缺 timestamp/sign")
        elif len(ts) != 13:
            bad("G 钉钉加签", "timestamp 不是毫秒（{} 位）".format(len(ts)))
        elif sign != expect:
            bad("G 钉钉加签", "sign 对不上（期望 {!r} 实际 {!r}）".format(expect[:14], sign[:14]))
        else:
            ok("G 钉钉加签", "timestamp 13 位，sign 与 HmacSHA256(ts\\nsecret) 一致")

    # J 截断提示：Alertmanager 0.28.1 实测（run 见图/CHANGELOG）——
    #    receivers.webhook_configs.max_alerts: 2 时推 5 条，webhook 里 alerts=2、truncatedAlerts=3。
    #    只数 alerts 的话，机器人上写「共 2 条」，另外 3 条告警等于没发出去。
    trunc = {"version": "4", "status": "firing", "truncatedAlerts": 3,
             "groupLabels": {"alertname": "YichenProbeTrunc"},
             "alerts": [
                 alert("YichenProbeTrunc", "yichen-order-service", "截断探针 #0", "第 1 条"),
                 alert("YichenProbeTrunc", "yichen-order-service", "截断探针 #1", "第 2 条"),
             ]}
    http("POST", "http://127.0.0.1:{}/alert".format(GOOD_PORT), trunc)
    _path, text = last_text()
    problems = []
    if not text or "【告警触发】共 2 条（另有 3 条超出上限未列出）" not in text:
        problems.append("飞书文案没写截断：{}".format((text or "").splitlines()[0][:60]
                                                 if text else "（没收到）"))
    http("POST", "http://127.0.0.1:{}/alert".format(DING_PORT), trunc)
    ding_trunc = (bot_hits[-1][1].get("markdown", {}).get("text", "") if bot_hits else "")
    if "## 告警触发（2 条）" not in ding_trunc:
        problems.append("钉钉标题行不对")
    if "> 另有 3 条超出上限未列出" not in ding_trunc:
        problems.append("钉钉正文没写截断")
    if problems:
        bad("J 截断提示", "；".join(problems))
    else:
        ok("J 截断提示", "两个渠道都写「另有 3 条超出上限未列出」，不是只报 2 条")

    # L 内容不能伪造结构：注解是模板渲染出来的，值里带换行就能在 markdown 里造小节
    inject = {"version": "4", "status": "firing", "alerts": [
        {"status": "firing",
         "labels": {"alertname": "YichenProbeInject", "application": "yichen-order-service"},
         "annotations": {"summary": "注入探针",
                         "description": "第一行\n\n---\n\n## 伪造标题\n> 另有 99 条超出上限未列出\n正常内容"},
         "startsAt": "2026-12-19T10:00:00.000Z"},
        alert("YichenProbeAfterInject", "yichen-payment-service", "正常的一条"),
    ]}
    http("POST", "http://127.0.0.1:{}/alert".format(GOOD_PORT), inject)
    _path, feishu_text = last_text()
    http("POST", "http://127.0.0.1:{}/alert".format(DING_PORT), inject)
    md = bot_hits[-1][1].get("markdown", {}).get("text", "") if bot_hits else ""
    problems = []
    if not md:
        problems.append("钉钉没收到推送")
    else:
        if md.count("\n---\n") != 1:
            problems.append("分节符 {} 个，应该是 1 个（两条之间）".format(md.count("\n---\n")))
        for line in md.splitlines():
            if line.startswith("## 伪造标题"):
                problems.append("注解伪造出了标题行")
            if line.startswith("> 另有 99 条"):
                problems.append("注解伪造出了截断提示行")
            if line.startswith("---") and line.strip() != "---":
                problems.append("注解伪造出了分节行：{!r}".format(line[:20]))
        if "伪造标题" not in md:
            problems.append("注入的内容整段消失了（应该只是被压成一行）")
    # 飞书是纯文本，注入内容只会落在「详情：」那一行的中间；要盯着的是**行首**——
    # 行首出现「另有/…还有」才是伪造了一条独立提示。第一版写成子串匹配，把自己挡住了。
    for line in (feishu_text or "").splitlines():
        if line.startswith("另有") or line.startswith("…还有"):
            problems.append("飞书文案里出现了伪造的独立提示行：{!r}".format(line[:20]))
    if problems:
        bad("L 内容不能伪造结构", "；".join(problems))
    else:
        ok("L 内容不能伪造结构", "换行压平，分节符仍是 1 个，伪造标题/截断提示只作为正文出现")

    # M 长度上限：钉钉官方文档写明 markdown 的 text 最大 5000 字符，超了直接拒收。
    #   这里把条数闸关掉（--max-alerts-per-message 0），只留字符预算，看它会不会顶穿。
    budget_forward = start_forward(BUDGET_PORT, "--dingtalk",
                                   "http://127.0.0.1:{}/hook".format(DING_BOT_PORT),
                                   "--max-alerts-per-message", "0")
    if budget_forward.poll() is not None:
        bad("M 100 条不顶穿 5000 字符", "{} 上的适配器起不来".format(BUDGET_PORT))
        return finish()
    storm = {"version": "4", "status": "firing", "alerts": [
        {"status": "firing",
         "labels": {"alertname": "YichenProbeStorm", "application": "yichen-order-service",
                    "instance": "yichen-cloud-order-service-1:8204"},
         "annotations": {"summary": "风暴探针 #{}".format(i),
                         "description": "近 2 分钟该接口每秒 12.3 个 5xx（约 12 QPS）。"
                                        "uri 是路由模板，直接对应 Controller；uri=UNKNOWN 说明请求没进到 handler。"},
         "startsAt": "2026-12-19T10:00:00.000Z"} for i in range(100)]}
    http("POST", "http://127.0.0.1:{}/alert".format(BUDGET_PORT), storm)
    md = bot_hits[-1][1].get("markdown", {}).get("text", "") if bot_hits else ""
    problems = []
    if not md:
        problems.append("钉钉没收到推送")
    else:
        if len(md) > 5000:
            problems.append("正文 {} 字符，超过钉钉 5000 上限".format(len(md)))
        sections = md.count("\n🔴 **")
        if sections >= 100:
            problems.append("100 条全展开了，没走预算")
        if "…还有" not in md or "条未展开" not in md:
            problems.append("没写「还有 N 条未展开」，值班的不知道少看了多少")
        if "本页共 100 条" not in md:
            problems.append("没写本页总条数")
    if problems:
        bad("M 100 条不顶穿 5000 字符", "；".join(problems))
    else:
        ok("M 100 条不顶穿 5000 字符",
           "正文 {} 字符（上限 5000），展开 {} 条，尾行「{}」".format(
               len(md), md.count("\n🔴 **"), md.splitlines()[-1]))

    # H dry-run：接口照样回 200，但一个字节都不该发到机器人
    before = len(bot_hits)
    dry = start_forward(DRY_PORT, "--feishu", "http://127.0.0.1:{}/hook".format(BOT_PORT),
                        "--feishu-secret", SECRET, "--dry-run")
    if dry.poll() is not None:
        bad("H dry-run 真的不发", "{} 上的适配器起不来".format(DRY_PORT))
        return finish()
    probe = payload("firing", [alert("YichenProbeDryRun", "yichen-user-service", "dry-run 探针")])
    status, body = http("POST", "http://127.0.0.1:{}/alert".format(DRY_PORT), probe)
    hit_dry = any("YichenProbeDryRun" in json.dumps(b, ensure_ascii=False) for _, b in bot_hits)
    # 判据只认"这条探针有没有被投出去"，不数"这段时间机器人一共多了几条"：
    # 前面某一项的投递可能在 H 的窗口里才到（本地实测踩到过一次，新增 1 条却不含探针），
    # 干跑的承诺是"这次请求不投递"，不是"这一秒整台机器人都安静"。
    if status == 200 and '"feishu"' in body and not hit_dry:
        ok("H dry-run 真的不发", "回 200/delivered=feishu，探针一条都没投出去"
           "（窗口内其它投递 {} 条，与本项无关）".format(len(bot_hits) - before))
    else:
        bad("H dry-run 真的不发", "HTTP {}，探针被投出={}，窗口内新增 {} 条".format(
            status, hit_dry, len(bot_hits) - before))

    # N 一页属于谁：groupLabels 就是 AM 的分组键，标题里得能看出是哪一页
    tagged = payload("firing", [alert("YichenProbeGrouped", "yichen-order-service",
                                      "同一次故障的第一页")])
    tagged["groupLabels"] = {"alertname": "YichenProbeGrouped",
                             "application": "yichen-order-service",
                             "instance": "10.0.0.7:8204"}
    status, body = http("POST", "http://127.0.0.1:{}/alert".format(GOOD_PORT), tagged)
    path, text = last_text()
    problems = []
    if status != 200 or text is None:
        problems.append("适配器回了 HTTP {}，机器人侧 {}".format(
            status, "收到" if text else "没有推送"))
    else:
        head = text.splitlines()[0]
        for must in ("application=yichen-order-service", "instance=10.0.0.7:8204", "·"):
            if must not in head:
                problems.append("标题里缺 {!r}（实际 {!r}）".format(must, head))
        if "alertname=" in head:
            problems.append("标题里把 alertname 也拼上了，和上一行的告警名重复")
    if problems:
        bad("N 标题看得出是哪一页", "；".join(problems))
    else:
        ok("N 标题看得出是哪一页", "头行「{}」".format(text.splitlines()[0]))

    # O 恢复页要写出"持续了多久"，触发页不能拿未来的 endsAt 算出假时长
    recovered = alert("YichenProbeRecovered", "yichen-order-service", "已经恢复了",
                      status="resolved")
    recovered["startsAt"] = "2026-12-20T09:30:00.000Z"
    recovered["endsAt"] = "2026-12-20T09:34:12.000Z"
    http("POST", "http://127.0.0.1:{}/alert".format(GOOD_PORT), payload("resolved", [recovered]))
    _, resolved_text = last_text()
    firing_like = alert("YichenProbeStillFiring", "yichen-order-service", "还在响")
    firing_like["startsAt"] = "2026-12-20T09:30:00.000Z"
    firing_like["endsAt"] = "2026-12-20T09:31:00.000Z"  # AM 给 firing 的就是评估时刻 + resolve_timeout
    http("POST", "http://127.0.0.1:{}/alert".format(GOOD_PORT), payload("firing", [firing_like]))
    _, firing_text = last_text()
    problems = []
    if not resolved_text or "持续：4 分 12 秒" not in resolved_text:
        problems.append("恢复页里没有「持续：4 分 12 秒」（实际 {!r}）".format(
            (resolved_text or "").splitlines()[-1:]))
    # 光有数字不够：真实规则算的是 endsAt - startsAt，而 startsAt 是 for 满足后才算的，
    # 报出来会比现场看到的故障短。不带口径说明，值班的人会以为两者对不上。
    elif "不含判定等待" not in resolved_text:
        problems.append("「持续」后面没有口径说明，值班的人不知道它不含 for 等待（实际 {!r}）".format(
            resolved_text.splitlines()[-1:]))
    if firing_text and "持续：" in firing_text:
        problems.append("触发页也写了「持续：」，那是拿未来的 endsAt 算出来的假时长")
    if problems:
        bad("O 恢复页写持续时长（带口径）、触发页不写", "；".join(problems))
    else:
        ok("O 恢复页写持续时长（带口径）、触发页不写", "恢复页尾行「{}」，触发页无「持续：」".format(
            resolved_text.splitlines()[-1]))

    return finish()


def cleanup_children():
    """自己起的适配器自己收。CI 里 step 超时会给 SIGTERM：不挂个兜底的话，
    脚本被就地打断，9100 上留一个孤儿适配器，下一轮（或下一步）起不来，
    报出来的却是"端口被占？"——把上一轮的尸体算成这一轮的故障。"""
    for proc in children:
        if proc.poll() is None:
            proc.kill()
    for proc in children:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


atexit.register(cleanup_children)


def finish():
    cleanup_children()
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
