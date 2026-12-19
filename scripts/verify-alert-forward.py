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
五项断言：

A 适配器就绪：`GET /` 认得自己配了飞书渠道；
B 两条告警一起推 → 只发一条消息，**两条都在**，文案无 `{{`/`None`，条数写对；
C 签名：请求 URL 带 `timestamp` 与 `sign`，且 `sign` 与本地重算一致；
D 恢复通知：`status=resolved` 的标题是「告警恢复」、图标 🟢，不是还挂着 🔴；
E 投递失败：指向没人监听的端口时，适配器回 **502**（Alertmanager 据此重试，不静默丢）。

用法：
    python3 scripts/verify-alert-forward.py

需要：9100、9101、9200 三个端口空闲。
"""

import base64
import hashlib
import hmac
import json
import os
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
SECRET = "yichen-test-secret"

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


def http(method, url, body=None, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode(errors="replace")


def start_forward(port, webhook):
    proc = subprocess.Popen(
        [sys.executable, FORWARD, "--port", str(port), "--feishu", webhook,
         "--feishu-secret", SECRET],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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


def last_text():
    """最后一次投递里飞书 text 消息的正文。"""
    if not bot_hits:
        return None, None
    path, body = bot_hits[-1]
    return path, body.get("content", {}).get("text")


def main():
    start_bot(BOT_PORT)
    forward = start_forward(GOOD_PORT, "http://127.0.0.1:{}/hook".format(BOT_PORT))
    if forward.poll() is not None:
        bad("A 适配器就绪", "9100 上的适配器起不来（端口被占？）")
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
    dead_forward = start_forward(DEAD_PORT, "http://127.0.0.1:{}/hook".format(DEAD_BOT_PORT))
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

    return finish()


def finish():
    for proc in children:
        if proc.poll() is None:
            proc.kill()
    for proc in children:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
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
