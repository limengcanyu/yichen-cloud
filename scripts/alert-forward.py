#!/usr/bin/env python3
"""告警转发：把 Alertmanager 的 webhook 翻译成飞书/钉钉群机器人能吃的格式。

为什么需要这一层：Alertmanager 只会推自己的 JSON 结构，
飞书要 `{"msg_type":"text","content":{"text":...}}`，钉钉要 `{"msgtype":"markdown",...}`，
协议不通，所以中间必须有个适配器。本脚本就是那个适配器。

链路：
    Prometheus → Alertmanager → 本脚本 :9100/alert → 飞书/钉钉 webhook

用法：
    # 飞书（webhook 地址里带 secret 时用 --feishu-secret）
    ALERT_FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/xxx \\
        scripts/alert-forward.py

    # 钉钉
    ALERT_DINGTALK_WEBHOOK=https://oapi.dingtalk.com/robot/send?access_token=xxx \\
        scripts/alert-forward.py

    # 只打印不发送，用来核对格式
    scripts/alert-forward.py --dry-run

然后把 deploy/alertmanager/alertmanager.yml 的 receiver 指向 http://<host>:9100/alert。

自测：加 --dry-run 后按 Alertmanager 的格式 POST 一个 payload，脚本会打印翻译结果而不发送。
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ARGS = None

# 告警级别到颜色的映射，飞书卡片与钉钉 markdown 共用
SEVERITY_COLOR = {"critical": "red", "warning": "orange", "info": "blue"}


def format_alert(alert, bold=True):
    """一条告警 -> 几行文本。缺字段就跳过那一行，不打印 None。

    bold 只对钉钉生效：钉钉是 markdown，飞书 text 消息里的 ** 会原样显示成星号。
    """
    if not isinstance(alert, dict):
        return "⚠️ 无法解析的告警条目（{!r}）".format(str(alert)[:40])
    # 走 webhook 的载荷正常都是 dict，但上游中间件改过一个字段就可能变成 null/字符串；
    # 这里忍一下，宁可少一行也别让整批 500——500 会让 Alertmanager 无休止重试同一页。
    labels = alert.get("labels") or {}
    annotations = alert.get("annotations") or {}
    if not isinstance(labels, dict):
        labels = {}
    if not isinstance(annotations, dict):
        annotations = {}
    status = alert.get("status", "firing")
    icon = "🔴" if status == "firing" else "🟢"
    name = labels.get("alertname", "未知告警")
    lines = [
        f"{icon} **{name}**" if bold else f"{icon} {name}",
        f"实例：{labels.get('instance', '-')}　服务：{labels.get('application', '-')}",
    ]
    if annotations.get("summary"):
        lines.append(f"概要：{annotations['summary']}")
    if annotations.get("description"):
        lines.append(f"详情：{annotations['description']}")
    if alert.get("startsAt"):
        lines.append(f"开始于：{alert['startsAt'][:19]}")
    return "\n".join(lines)


def truncated_count(payload):
    """Alertmanager 配了 max_alerts 时，被截掉的部分只在 truncatedAlerts 里，alerts 里没有。

    不读这个字段的后果：一页 5 条告警被截成 2 条，机器人上写「共 2 条」，
    值班的人以为只有 2 条在响，剩下 3 条永远没人看。
    """
    try:
        return max(0, int(payload.get("truncatedAlerts") or 0))
    except (TypeError, ValueError):
        return 0


def alert_list(payload):
    """alerts 不是列表时返回空列表，避免 len() 直接抛。"""
    alerts = payload.get("alerts")
    return alerts if isinstance(alerts, list) else []


def build_text(payload, bold=False):
    """整个 webhook -> 一段纯文本（飞书 text 消息与 dry-run 都用它）"""
    status = payload.get("status", "firing")
    head = "告警触发" if status == "firing" else "告警恢复"
    alerts = alert_list(payload)
    extra = truncated_count(payload)
    head_line = f"【{head}】共 {len(alerts)} 条"
    if extra:
        head_line += f"（另有 {extra} 条超出上限未列出）"
    parts = [head_line]
    for alert in alerts:
        parts.append("")
        parts.append(format_alert(alert, bold=bold))
    return "\n".join(parts)


def build_feishu(payload):
    """飞书自定义机器人：text 消息最稳，卡片在部分老版本会报格式错误"""
    return {"msg_type": "text", "content": {"text": build_text(payload)}}


def build_dingtalk(payload):
    """钉钉自定义机器人：markdown 才有换行与加粗"""
    status = payload.get("status", "firing")
    head = "告警触发" if status == "firing" else "告警恢复"
    alerts = alert_list(payload)
    extra = truncated_count(payload)
    text = f"## {head}（{len(alerts)} 条）\n\n"
    if extra:
        text += f"> 另有 {extra} 条超出上限未列出（Alertmanager max_alerts）\n\n"
    text += "\n\n---\n\n".join(format_alert(a) for a in alerts)
    return {"msgtype": "markdown", "markdown": {"title": f"{head} yichen-cloud", "text": text}}


def feishu_sign(secret, timestamp):
    """飞书签名：以 timestamp\\n secret 为 key，对空串做 HmacSHA256 再 base64"""
    key = f"{timestamp}\n{secret}".encode()
    digest = hmac.new(key, b"", digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def dingtalk_sign(secret, timestamp_ms):
    """钉钉加签：stringToSign = timestamp + "\n" + secret，用它做 HmacSHA256 的消息，secret 当 key。"""
    string_to_sign = "{}\n{}".format(timestamp_ms, secret)
    digest = hmac.new(secret.encode(), string_to_sign.encode(), digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def post_json(url, payload, timeout=5):
    body = json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode(errors="replace")


def deliver(payload):
    """按配置的渠道发送，返回 (渠道, 结果摘要)"""
    if ARGS.feishu:
        msg = build_feishu(payload)
        url = ARGS.feishu
        if ARGS.feishu_secret:
            ts = str(int(time.time()))
            # sign 是 base64，里面常有 + / =：原样拼进 query 时 + 会被对端解成空格，
            # 签名校验必然失败（飞书回 19021 sign match fail）。必须整体转义。
            sign = urllib.parse.quote(feishu_sign(ARGS.feishu_secret, ts), safe="")
            url = f"{url}{'&' if '?' in url else '?'}timestamp={ts}&sign={sign}"
        if ARGS.dry_run:
            return "feishu", json.dumps(msg, ensure_ascii=False)[:200]
        code, body = post_json(url, msg)
        return "feishu", f"HTTP {code} {body[:120]}"

    if ARGS.dingtalk:
        msg = build_dingtalk(payload)
        url = ARGS.dingtalk
        if ARGS.dingtalk_secret:
            # 钉钉用毫秒时间戳；加签机器人没带 sign 时直接回 310000（keywords/sign 校验失败）
            ts = str(int(time.time() * 1000))
            sign = urllib.parse.quote(dingtalk_sign(ARGS.dingtalk_secret, ts), safe="")
            url = f"{url}{'&' if '?' in url else '?'}timestamp={ts}&sign={sign}"
        if ARGS.dry_run:
            return "dingtalk", json.dumps(msg, ensure_ascii=False)[:200]
        code, body = post_json(url, msg)
        return "dingtalk", f"HTTP {code} {body[:120]}"

    return "none", "未配置 webhook"


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if not self.path.startswith("/alert"):
            self.send_error(404, "only /alert")
            return
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            print(f"[forward] 非法 JSON：{exc}", flush=True)
            self.send_error(400, "invalid json")
            return

        text = build_text(payload)
        extra = truncated_count(payload)
        print(f"[forward] {datetime.now().strftime('%H:%M:%S')} 收到 {payload.get('status')} "
              f"{len(alert_list(payload))} 条"
              + (f"（另有 {extra} 条被 Alertmanager 截断）" if extra else ""), flush=True)
        if ARGS.dry_run or ARGS.verbose:
            print(text, flush=True)

        try:
            channel, result = deliver(payload)
            print(f"[forward] 已投递 {channel}: {result}", flush=True)
            body = {"delivered": channel, "result": result}
            code = 200
        except Exception as exc:  # 投递失败要让 Alertmanager 知道，它才好重试
            print(f"[forward] 投递失败：{exc}", flush=True)
            body = {"delivered": None, "error": str(exc)}
            code = 502

        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body, ensure_ascii=False).encode())

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({
            "ok": True,
            "feishu": bool(ARGS.feishu),
            "dingtalk": bool(ARGS.dingtalk),
            "dryRun": ARGS.dry_run,
        }).encode())

    def log_message(self, *args):
        pass


def main():
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9100)
    parser.add_argument("--feishu", default=os.getenv("ALERT_FEISHU_WEBHOOK", ""),
                        help="飞书机器人 webhook，也可用环境变量 ALERT_FEISHU_WEBHOOK")
    parser.add_argument("--feishu-secret", default=os.getenv("ALERT_FEISHU_SECRET", ""),
                        help="飞书机器人开启了签名校验时填")
    parser.add_argument("--dingtalk", default=os.getenv("ALERT_DINGTALK_WEBHOOK", ""),
                        help="钉钉机器人 webhook，也可用环境变量 ALERT_DINGTALK_WEBHOOK")
    parser.add_argument("--dingtalk-secret", default=os.getenv("ALERT_DINGTALK_SECRET", ""),
                        help="钉钉机器人开启了加签时填（不加签的机器人不用）")
    parser.add_argument("--dry-run", action="store_true", help="只打印翻译结果，不真的发送")
    parser.add_argument("--verbose", action="store_true", help="把翻译后的文本打到控制台")
    ARGS = parser.parse_args()

    if not ARGS.feishu and not ARGS.dingtalk and not ARGS.dry_run:
        print("[forward] 既没有 webhook 也没开 --dry-run，收到的告警只会被记一笔", file=sys.stderr)

    server = ThreadingHTTPServer(("0.0.0.0", ARGS.port), Handler)
    channels = ", ".join(c for c, ok in [("feishu", ARGS.feishu), ("dingtalk", ARGS.dingtalk)] if ok) or "无"
    print(f"[forward] 监听 :{ARGS.port}，渠道 {channels}"
          f"{'（dry-run）' if ARGS.dry_run else ''}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[forward] 退出", flush=True)
        return 0


if __name__ == "__main__":
    sys.exit(main())