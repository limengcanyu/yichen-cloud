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
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ARGS = None

# 告警级别到颜色的映射，飞书卡片与钉钉 markdown 共用
SEVERITY_COLOR = {"critical": "red", "warning": "orange", "info": "blue"}

# 一条消息最多展开多少条告警。群里一屏就十来行，真塞 100 条没人读。
DEFAULT_MAX_ALERTS_PER_MESSAGE = 20

# 单条消息的字符预算。钉钉官方文档写明 markdown 的 text "最大不超过 5000 字符"
# （open.dingtalk.com/document/group/message-types-and-data-format），超了直接被拒；
# 拒收 → 适配器回 502 → AM 按退避无限重试同一页，而这一页永远发不出去。
# 留 500 字符余量给标题、分节和"还有 N 条"。
DEFAULT_MAX_CHARS = 4500


def flatten(value):
    """把标签/注解的值压成一行。

    值是模板渲染出来的：`{{ $labels.instance }}` 这类插进去的东西，
    只要带一个换行，就能在 markdown 里凭空造出一个小节——`\n\n---\n\n` 是分节符，
    `\n## xxx` 是标题，`\n> 另有 99 条…` 能把截断提示伪造成假的。
    压平之后结构只由我们自己的代码决定，内容只能影响它那一行。
    """
    return " ".join(str(value).split())


def max_alerts_per_message():
    try:
        return max(0, int(getattr(ARGS, "max_alerts_per_message", 0)))
    except (TypeError, ValueError):
        return DEFAULT_MAX_ALERTS_PER_MESSAGE


def max_chars():
    try:
        return max(0, int(getattr(ARGS, "max_chars", 0)))
    except (TypeError, ValueError):
        return DEFAULT_MAX_CHARS


def fit_alerts(payload, render_one):
    """按条数与字符预算挑出要展开的告警，返回 (渲染好的段落, 没展开的条数)。

    只看条数不够：100 条告警光纯文本就 3 万多字节，钉钉 markdown 5000 字符上限直接顶穿。
    所以两条闸都留着——条数管"读不读得下去"，字符预算管"发不发得出去"。
    """
    alerts = alert_list(payload)
    cap = max_alerts_per_message()
    budget = max_chars()
    parts, used = [], 0
    for index, item in enumerate(alerts):
        if cap and index >= cap:
            return parts, len(alerts) - index
        block = render_one(item)
        cost = len(block) + (len("\n\n---\n\n") if parts else 0)
        if budget and used + cost > budget:
            return parts, len(alerts) - index
        parts.append(block)
        used += cost
    return parts, 0


def _parse_ts(value):
    """AM 的时间是 RFC3339（带 Z、可能带纳秒）。解析不了就回 None，绝不抛。"""
    text = flatten(value or "").strip()
    if not text or text.startswith("0001-01-01"):
        return None
    for fmt, size in (("%Y-%m-%dT%H:%M:%S", 19), ("%Y-%m-%dT%H:%M", 16)):
        try:
            return datetime.strptime(text[:size], fmt)
        except ValueError:
            continue
    return None


def duration_text(alert):
    """故障持续了多久：resolved 时才写。

    firing 的 endsAt 是零值（0001-01-01），拿它算会得出"持续 -2025 天"这种数；
    ended 早于 started（AM 补的 resolve_timeout 边界、手工塞探针）也算不出来。
    这两种情况宁可不写，也不要写一个错的时间——值班的人会按这个数判断影响面。

    算出来的是 `endsAt - startsAt`，而真实规则的 `startsAt` 是 `for` 满足之后才开始算的
    （第一百零九轮实测：停机 75 秒、算出 45 秒），所以文案必须带口径说明，
    否则值班的人会以为"只响了 45 秒"和"停了 75 秒"是两件事对不上。
    """
    # 只看 resolved：firing 的 endsAt 不是"结束时间"，而是"再评估一次的时刻"（AM 给的是
    # 评估时刻 + resolve_timeout，永远在未来），拿它算会写出"持续：1 分"这种假时长。
    if flatten(alert.get("status") or "").strip().lower() != "resolved":
        return ""
    started = _parse_ts(alert.get("startsAt"))
    ended = _parse_ts(alert.get("endsAt"))
    if not started or not ended:
        return ""
    seconds = int((ended - started).total_seconds())
    if seconds < 0:
        return ""
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days} 天 {hours} 小时" if hours else f"{days} 天"
    if hours:
        return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"
    if minutes:
        return f"{minutes} 分 {secs} 秒" if secs else f"{minutes} 分"
    return f"{secs} 秒"


# 第一百一十七轮：文案里的"开始于"原本直接抄 `startsAt` 前 19 个字符——那是 Alertmanager
# 给的 UTC 时钟，带 T、不带时区。值班的人在北京看着 `开始于：2026-12-21T07:06:23`，
# 其实是 15:06:23，差了整整 8 小时，按它算影响面全错。
# 时区必须写死成偏移量，不能靠 `astimezone()` 跟进程本地时区走：
# 本机是 CST、CI runner 是 UTC，跟本地走就会"本地绿、CI 绿出来的字不一样"。
TZ_OFFSET_HOURS = int(os.getenv("ALERT_TZ_OFFSET", "8"))


def display_tz():
    return timezone(timedelta(hours=TZ_OFFSET_HOURS))


def started_text(alert):
    """把 startsAt（UTC）换成本地时间，并写明是哪个时区。

    解析不了就原样附上，并标注"时区未识别"——宁可让人看出这是没换算过的，
    也不要装成换算过的时间。
    """
    raw = flatten((alert or {}).get("startsAt") or "").strip()
    if not raw:
        return ""
    parsed = _parse_ts(raw)
    if parsed is None:
        return f"开始于：{raw[:19]}（时区未识别）"
    local = parsed.replace(tzinfo=timezone.utc).astimezone(display_tz())
    label = "北京时间" if TZ_OFFSET_HOURS == 8 else "UTC+{}".format(TZ_OFFSET_HOURS)
    return "开始于：{}（{}）".format(local.strftime("%Y-%m-%d %H:%M:%S"), label)


# 口径说明：跟着「持续：」那一行走，放在群消息里。刻意不含数字——
# verify-alert-span.py / verify-alert-rules.sh 都按 "持续：" 后面第一个数值段解析，
# 说明里再出现数字会被算进时长。
SPAN_NOTE = "（从开始响算起，不含判定等待）"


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
    name = flatten(labels.get("alertname", "未知告警"))
    lines = [
        f"{icon} **{name}**" if bold else f"{icon} {name}",
        f"实例：{flatten(labels.get('instance', '-'))}　服务：{flatten(labels.get('application', '-'))}",
    ]
    if annotations.get("summary"):
        lines.append(f"概要：{flatten(annotations['summary'])}")
    if annotations.get("description"):
        lines.append(f"详情：{flatten(annotations['description'])}")
    started = started_text(alert)
    if started:
        lines.append(started)
    span = duration_text(alert)
    if span:
        lines.append(f"持续：{span}{SPAN_NOTE}")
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


def group_tag(payload):
    """这一页属于谁：AM 的 groupLabels 就是分组键，写进标题里。

    同一次故障按 application 拆成两页时，两条消息原本都只写「共 1 条」——值班的人
    看不出它们是同一件事的两页、还是两次不同的故障，也看不出哪一页对应哪个服务。
    """
    labels = payload.get("groupLabels")
    if not isinstance(labels, dict):
        return ""
    parts = []
    for key in sorted(labels):
        if key == "alertname":
            continue
        value = flatten(labels[key]).strip()
        if not value or value == "-":
            continue
        parts.append("{}={}".format(key, value[:40]))
    return " · ".join(parts)


def build_text(payload, bold=False):
    """整个 webhook -> 一段纯文本（飞书 text 消息与 dry-run 都用它）"""
    status = payload.get("status", "firing")
    head = "告警触发" if status == "firing" else "告警恢复"
    alerts = alert_list(payload)
    extra = truncated_count(payload)
    head_line = f"【{head}】共 {len(alerts)} 条"
    if extra:
        head_line += f"（另有 {extra} 条超出上限未列出）"
    tag = group_tag(payload)
    if tag:
        head_line += f" · {tag}"
    blocks, hidden = fit_alerts(payload, lambda a: format_alert(a, bold=bold))
    parts = [head_line]
    for block in blocks:
        parts.append("")
        parts.append(block)
    if hidden:
        parts.append("")
        parts.append(f"…还有 {hidden} 条未展开（本页共 {len(alerts)} 条）")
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
    blocks, hidden = fit_alerts(payload, format_alert)
    tag = group_tag(payload)
    text = f"## {head}（{len(alerts)} 条）"
    if tag:
        text += f" · {tag}"
    text += "\n\n"
    if extra:
        text += f"> 另有 {extra} 条超出上限未列出（Alertmanager max_alerts）\n\n"
    text += "\n\n---\n\n".join(blocks)
    if hidden:
        text += f"\n\n…还有 {hidden} 条未展开（本页共 {len(alerts)} 条）"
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


# AM 会同时推好几页（一页一个请求），ThreadingHTTPServer 下几个 handler 并行 print：
# 一次 print 是"写正文"+"写换行"两次 write，撞一起就成了
# `收到 firing 1 条[forward] 19:31:36 收到 firing 1 条`——两页挤一行，
# 按行数断言的人会以为丢了一页，日志本身也没法读。
SAY_LOCK = threading.Lock()


def say(text):
    """整条日志一次写出去（含换行），并发时不会和别人拼在一行。"""
    with SAY_LOCK:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if not self.path.startswith("/alert"):
            self.send_error(404, "only /alert")
            return
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            say(f"[forward] 非法 JSON：{exc}")
            self.send_error(400, "invalid json")
            return

        text = build_text(payload)
        extra = truncated_count(payload)
        say(f"[forward] {datetime.now().strftime('%H:%M:%S')} 收到 {payload.get('status')} "
            f"{len(alert_list(payload))} 条"
            + (f"（另有 {extra} 条被 Alertmanager 截断）" if extra else ""))
        if ARGS.dry_run or ARGS.verbose:
            say(text)

        try:
            channel, result = deliver(payload)
            say(f"[forward] 已投递 {channel}: {result}")
            body = {"delivered": channel, "result": result}
            code = 200
        except Exception as exc:  # 投递失败要让 Alertmanager 知道，它才好重试
            say(f"[forward] 投递失败：{exc}")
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
    parser.add_argument("--max-alerts-per-message", type=int,
                        default=int(os.getenv("ALERT_MAX_ALERTS_PER_MESSAGE",
                                              DEFAULT_MAX_ALERTS_PER_MESSAGE)),
                        help="一条消息最多展开几条告警，超出的只报个数（0 = 不限，仅测试用）")
    parser.add_argument("--max-chars", type=int,
                        default=int(os.getenv("ALERT_MAX_CHARS", DEFAULT_MAX_CHARS)),
                        help="单条消息的字符预算（钉钉 markdown 上限 5000 字符，默认留余量 4500）")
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