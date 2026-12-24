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

    # 两个都配就都发（早先这里每个分支都 return，钉钉一条也收不到）
    # 任一渠道拒收——HTTP 非 2xx，或 200 但业务码非 0（飞书 code、钉钉 errcode）——
    # 都回 502 让 Alertmanager 重试；代价是已成功的渠道会重复收到同一页
    ALERT_FEISHU_WEBHOOK=... ALERT_DINGTALK_WEBHOOK=... scripts/alert-forward.py

    # 只打印不发送，用来核对格式
    scripts/alert-forward.py --dry-run

然后把 deploy/alertmanager/alertmanager.yml 的 receiver 指向 http://<host>:9100/alert。

自测：加 --dry-run 后按 Alertmanager 的格式 POST 一个 payload，脚本会打印翻译结果而不发送。

渠道自证（第一百三十四轮）：投递成功 ≠ 被看见。机器人被踢出群、token 过期时，
webhook 也许还回 200 或者回一个非 0 业务码，而群里一条都没有。所以这里按渠道记账，
并在 /metrics 暴露三个数（Prometheus 抓 :9100）：

    yichen_alert_forward_delivery_total{channel,result}   成功/失败次数
    yichen_alert_forward_last_success_seconds{channel}    最后一次真成功的 epoch 秒（从未成功为 0）
    yichen_alert_forward_consecutive_failures{channel}    连续失败次数

判据只用 last_success_seconds——它和心跳那个评估时刻一样，是个**会走的数字**；
次数类指标会被"偶尔成功一次"骗过去，时刻不会。规则 YichenAlertChannelDead 在它
15 分钟不往前走时触发，并用 bot="cross" 走**另一个渠道**推出去（`POST /alert?channel=dingtalk`）。
用一个还能用的出口报告另一个出口坏了，而不是用坏掉的那个。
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
# 第一百一十八轮：预算原来只算告警块，头行和尾行完全在账外。实测预算 300、实发 665——
# 头行里的分组标签是"每个 key 取 40 字、不限个数"，K8s 那种长 pod 名一拼就点着。
TAG_MAX_CHARS = int(os.getenv("ALERT_TAG_MAX_CHARS", "120"))
# 尾行（…还有 N 条未展开）按最坏情况预留，实测最长 34 字，留 60。
FOOTER_RESERVE = 60
BLOCK_SEP = "\n\n"
TRIM_MARK = "…（已截断）"

# 第一百二十轮：AM 重推同一页是常态，不是意外。
#   - webhook 集成内部先带退避重试 10 次（10 秒内），全失败才报 will retry later；
#   - 之后按 group_interval（30 秒）继续补投，直到拿到 2xx。
# 于是"部分失败"（例如飞书成、钉钉 500）会让已经成功的那一侧收到同一页 10 次以上。
# 按"渠道 + 页指纹"记一份短期成功凭据：重推时已成功的渠道直接跳过，只补发没成的。
# 只记成功——失败那次不能留痕，否则重试会被自己挡掉。
DEDUPE_TTL = int(os.getenv("ALERT_DEDUPE_TTL", "300"))
# 内存里的去重表一重启就空，而 AM 的重试队列不重启——于是重启那一刻正在重试的页会再发一次。
# 给一个可选的落盘文件：启动时读回未过期的键，之后成功即追加一行。
# 格式是 JSON 行（{"k": 指纹, "t": epoch 秒}），追加写小行是原子的，半行最多丢一行。
DEDUPE_FILE = os.getenv("ALERT_DEDUPE_FILE", "")
_DEDUPE_LOCK = threading.Lock()
_DEDUPE = {}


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


def trim_block(block, room):
    """把一块告警裁到 room 字符内：整行整行地留，末尾标「已截断」。

    为什么不是直接丢掉：单条告警就超预算时（K8s 那种超长 instance、或多行 description），
    旧的行为是整页只剩「共 1 条，还有 1 条未展开」——占了一次推送，却一个字段都没给，
    读起来还像 bug。宁可给一条被裁到只剩前几行的，也比空页有用。
    """
    if room <= 0:
        return ""
    if len(block) <= room:
        return block
    lines, used = [], 0
    for line in block.splitlines():
        if used + len(line) + 1 + len(TRIM_MARK) > room:
            break
        lines.append(line)
        used += len(line) + 1
    if not lines:
        keep = max(0, room - len(TRIM_MARK))
        return (block[:keep] + TRIM_MARK) if keep else ""
    return "\n".join(lines) + "\n" + TRIM_MARK


def fit_alerts(payload, render_one, reserve=0):
    """按条数与字符预算挑出要展开的告警，返回 (渲染好的段落, 没展开的条数)。

    reserve 是"这一页的固定开销"：头行 + 尾行预留。不扣掉它，预算就只是"告警块的预算"，
    而机器人校验的是整条消息——两者差多少就超多少。

    只看条数不够：100 条告警光纯文本就 3 万多字节，钉钉 markdown 5000 字符上限直接顶穿。
    所以两条闸都留着——条数管"读不读得下去"，字符预算管"发不发得出去"。
    """
    alerts = alert_list(payload)
    cap = max_alerts_per_message()
    budget = max_chars()
    room = max(0, budget - reserve) if budget else 0
    parts, used = [], 0
    for index, item in enumerate(alerts):
        if cap and index >= cap:
            return parts, len(alerts) - index
        block = render_one(item)
        cost = len(block) + (len(BLOCK_SEP) if parts else 0)
        if budget and used + cost > room:
            if not parts and room > len(TRIM_MARK) + 20:
                trimmed = trim_block(block, room)
                if trimmed:
                    parts.append(trimmed)
                    return parts, len(alerts) - index - 1
            return parts, len(alerts) - index
        parts.append(block)
        used += cost
    return parts, 0


def compose(parts, head_line, hidden, total, sep):
    """把段落拼成一条消息；最后再按预算兜一次底（头行/尾行长度都受上游影响）。"""
    text = sep.join(p for p in parts if p)
    pieces = [head_line] + ([text] if text else [])
    body = "\n\n".join(pieces)
    if hidden:
        if not parts:
            # 一条都没展开时，"还有 N 条未展开（本页共 N 条）"读起来自相矛盾：
            # 说清楚是预算放不下，比让人以为漏了内容强。
            body += "\n\n…还有 {} 条未展开（字符预算不足，本页只报条数）".format(hidden)
        else:
            body += "\n\n…还有 {} 条未展开（本页共 {} 条）".format(hidden, total)
    return body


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
    tag = " · ".join(parts)
    # 标签个数是上游 group_by 决定的，不受我们控制：不封顶的话，头行能长到把整页顶穿。
    if len(tag) > TAG_MAX_CHARS:
        # 省略号也占一个字：截到 TAG_MAX_CHARS - 1 再补，标签段才真的不超过上限
        tag = tag[:TAG_MAX_CHARS - 1].rstrip(" ·") + "…"
    return tag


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
    reserve = len(head_line) + 2 + FOOTER_RESERVE
    blocks, hidden = fit_alerts(payload, lambda a: format_alert(a, bold=bold), reserve=reserve)
    return compose(blocks, head_line, hidden, len(alerts), BLOCK_SEP)


def build_feishu(payload):
    """飞书自定义机器人：text 消息最稳，卡片在部分老版本会报格式错误"""
    return {"msg_type": "text", "content": {"text": build_text(payload)}}


def build_dingtalk(payload):
    """钉钉自定义机器人：markdown 才有换行与加粗"""
    status = payload.get("status", "firing")
    head = "告警触发" if status == "firing" else "告警恢复"
    alerts = alert_list(payload)
    extra = truncated_count(payload)
    tag = group_tag(payload)
    head_line = f"## {head}（{len(alerts)} 条）"
    if tag:
        head_line += f" · {tag}"
    if extra:
        head_line += f"\n\n> 另有 {extra} 条超出上限未列出（Alertmanager max_alerts）"
    reserve = len(head_line) + 2 + FOOTER_RESERVE
    blocks, hidden = fit_alerts(payload, format_alert, reserve=reserve)
    text = compose(blocks, head_line, hidden, len(alerts), "\n\n---\n\n")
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


class DeliveryError(Exception):
    """有渠道没投出去（HTTP 非 2xx，或 2xx 但业务码不是 0）。handler 据此回 502。"""


def signed_url(channel, url):
    """加签。飞书秒级、钉钉毫秒级；两者都要求 sign 整体 URL 转义。"""
    if channel == "feishu" and ARGS.feishu_secret:
        ts = str(int(time.time()))
        # sign 是 base64，里面常有 + / =：原样拼进 query 时 + 会被对端解成空格，
        # 签名校验必然失败（飞书回 19021 sign match fail）。必须整体转义。
        sign = urllib.parse.quote(feishu_sign(ARGS.feishu_secret, ts), safe="")
        return f"{url}{'&' if '?' in url else '?'}timestamp={ts}&sign={sign}"
    if channel == "dingtalk" and ARGS.dingtalk_secret:
        # 钉钉用毫秒时间戳；加签机器人没带 sign 时直接回 310000（keywords/sign 校验失败）
        ts = str(int(time.time() * 1000))
        sign = urllib.parse.quote(dingtalk_sign(ARGS.dingtalk_secret, ts), safe="")
        return f"{url}{'&' if '?' in url else '?'}timestamp={ts}&sign={sign}"
    return url


def page_fingerprint(channel, payload):
    """一页的身份：渠道 + 状态 + 这条通知里每条告警的 (alertname, startsAt)。

    不把 annotations 算进去：同一面告警在重推之间 annotation 会被 AM 补上 resolved 时间之类，
    算进去就永远命中不了。也不看顺序，AM 重推时 alerts 的顺序不保证稳定。
    """
    parts = [str(payload.get("status", ""))]
    for alert in alert_list(payload):
        # 上游中间件会把 alerts 数组改坏（塞进字符串之类）。算指纹不能因此抛异常——
        # 否则一条坏条目就让整批回 502，正好是"坏条目不拖垮整批"要防的事。
        if not isinstance(alert, dict):
            continue
        labels = alert.get("labels")
        if not isinstance(labels, dict):
            labels = {}
        parts.append("{}|{}".format(labels.get("alertname", ""), alert.get("startsAt", "")))
    raw = channel + "\x1f" + "\x1f".join(sorted(parts))
    return hashlib.sha1(raw.encode()).hexdigest()


def dedupe_hit(key):
    """这个渠道在 TTL 内已经成功投过这一页？（顺手清掉过期的）"""
    if DEDUPE_TTL <= 0:
        return False
    now = time.time()
    with _DEDUPE_LOCK:
        expired = [k for k, ts in _DEDUPE.items() if now - ts >= DEDUPE_TTL]
        for k in expired:
            _DEDUPE.pop(k, None)
        ts = _DEDUPE.get(key)
    return ts is not None


def dedupe_load(path, ttl, now=None):
    """读回去重文件，丢掉过期的和坏行，返回 {指纹: 时间戳}。

    坏行不该让进程起不来：这文件只用来少发几条重复消息，宁可当成空的。
    """
    now = time.time() if now is None else now
    kept = {}
    if not path or ttl <= 0:
        return kept
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    key = item["k"]
                    ts = float(item["t"])
                except (ValueError, KeyError, TypeError):
                    continue
                if now - ts < ttl:
                    kept[key] = ts
    except OSError:
        pass
    return kept


def dedupe_compact(path, table):
    """启动时把文件重写成"只剩有效键"，运行期只追加，免得文件越滚越大。"""
    if not path:
        return 0
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            for key, ts in table.items():
                f.write(json.dumps({"k": key, "t": ts}) + "\n")
        os.replace(tmp, path)
    except OSError as exc:
        print(f"[forward] 去重文件写回失败（继续用内存表）：{exc}", file=sys.stderr, flush=True)
        return 0
    return len(table)


def dedupe_remember(key):
    if DEDUPE_TTL <= 0:
        return
    ts = time.time()
    with _DEDUPE_LOCK:
        _DEDUPE[key] = ts
        path = DEDUPE_FILE
    if path:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"k": key, "t": ts}) + "\n")
        except OSError as exc:  # 落盘失败只丢"跨重启"这一层，别把投递拖下水
            print(f"[forward] 去重文件追加失败（下次重启会丢这条）：{exc}", file=sys.stderr, flush=True)


def channel_ok(channel, body):
    """群机器人回 200 也可能是失败：飞书 code=19021（签名错）、钉钉 errcode=130101（被限流）。

    只看 HTTP 状态会把"渠道拒收"记成成功，Alertmanager 于是不重试，告警静默蒸发。
    """
    try:
        data = json.loads(body)
    except ValueError:
        return True  # 老机器人回纯文本 ok，认成功
    if not isinstance(data, dict):
        return True
    if channel == "feishu":
        for key in ("code", "StatusCode"):
            if key in data:
                return str(data[key]).strip() == "0"
        return True
    if channel == "dingtalk":
        return str(data.get("errcode", 0)).strip() == "0"
    return True


# 按渠道记账。只有真发出去（非 dry-run、非去重跳过）才计：
# 去重跳过不是"渠道病了"，把它算进成功会让 last_success 假装在走。
STATS = {}
STATS_LOCK = threading.Lock()


def stats_init(channels):
    with STATS_LOCK:
        for name in channels:
            STATS[name] = {"ok": 0, "fail": 0, "lastOkAt": 0.0, "consecFail": 0}


def stats_record(channel, ok):
    now = time.time()
    with STATS_LOCK:
        row = STATS.setdefault(channel, {"ok": 0, "fail": 0, "lastOkAt": 0.0, "consecFail": 0})
        if ok:
            row["ok"] += 1
            row["lastOkAt"] = now
            row["consecFail"] = 0
        else:
            row["fail"] += 1
            row["consecFail"] += 1


def stats_snapshot():
    with STATS_LOCK:
        return {name: dict(row) for name, row in STATS.items()}


def render_metrics():
    """Prometheus 文本格式。只报配置了的渠道——没配的渠道 last_success 恒 0，会天天报警。"""
    lines = [
        "# HELP yichen_alert_forward_delivery_total 按渠道和结果统计的投递次数",
        "# TYPE yichen_alert_forward_delivery_total counter",
    ]
    with STATS_LOCK:
        rows = {name: dict(row) for name, row in STATS.items()}
    for name in sorted(rows):
        lines.append(f'yichen_alert_forward_delivery_total{{channel="{name}",result="ok"}} '
                     f'{rows[name]["ok"]}')
        lines.append(f'yichen_alert_forward_delivery_total{{channel="{name}",result="fail"}} '
                     f'{rows[name]["fail"]}')
    lines += [
        "# HELP yichen_alert_forward_last_success_seconds 最后一次真成功的 epoch 秒（从未成功为 0）",
        "# TYPE yichen_alert_forward_last_success_seconds gauge",
    ]
    for name in sorted(rows):
        lines.append(f'yichen_alert_forward_last_success_seconds{{channel="{name}"}} '
                     f'{rows[name]["lastOkAt"]:.3f}')
    lines += [
        "# HELP yichen_alert_forward_consecutive_failures 连续失败次数（成功一次即归零）",
        "# TYPE yichen_alert_forward_consecutive_failures gauge",
    ]
    for name in sorted(rows):
        lines.append(f'yichen_alert_forward_consecutive_failures{{channel="{name}"}} '
                     f'{rows[name]["consecFail"]}')
    # 自己的时钟，按渠道各一行。规则用"本进程的 now - 本进程的 last_success"，不用 Prometheus 的
    # time()：容器与宿主的时钟差会让差值凭空多出几分钟（正是 126 那轮时间口径的老问题）。
    # 带 channel 标签是必须的——PromQL 的 `and`/`-` 按完整标签集匹配，
    # 不带它就只能 `ignoring(channel)`，而那样结果里也就没有 channel 了。
    lines += [
        "# HELP yichen_alert_forward_now_seconds 适配器自己的当前时间（给规则算落后用）",
        "# TYPE yichen_alert_forward_now_seconds gauge",
    ]
    now = time.time()
    for name in sorted(rows):
        lines.append(f'yichen_alert_forward_now_seconds{{channel="{name}"}} {now:.3f}')
    return "\n".join(lines) + "\n"


def deliver(payload, only=None):
    """把一页告警发给所有配置的渠道，返回 (渠道串, 结果摘要)。

    配了几个渠道就发几个——早先这里每个分支都 return，配了 feishu+dingtalk 时钉钉
    一条也收不到，而启动日志照样打印"渠道 feishu, dingtalk"。
    任一渠道失败就抛 DeliveryError，让 Alertmanager 重试；代价是已成功的渠道会重复收到，
    宁可重复不可丢，重复的那条带同样的 startsAt，肉眼可辨。

    `only` 来自 `POST /alert?channel=dingtalk`：Alertmanager 的跨通道路由用它把
    "飞书死了"这条通知只送钉钉，免得又掉回坏掉的那个出口。
    """
    targets = []
    if ARGS.feishu and (not only or only == "feishu"):
        targets.append(("feishu", ARGS.feishu, build_feishu(payload)))
    if ARGS.dingtalk and (not only or only == "dingtalk"):
        targets.append(("dingtalk", ARGS.dingtalk, build_dingtalk(payload)))
    names = ",".join(name for name, _url, _msg in targets)
    if not targets:
        return "none", ("未配置 webhook" if not only else f"渠道 {only} 未配置")
    if ARGS.dry_run:
        return names, json.dumps(targets[0][2], ensure_ascii=False)[:200]

    done, failed, skipped = [], [], []
    for name, url, msg in targets:
        key = page_fingerprint(name, payload)
        if dedupe_hit(key):
            skipped.append(name)
            say(f"[forward] 跳过 {name}：同一页 {DEDUPE_TTL} 秒内已投递成功过")
            continue
        try:
            code, body = post_json(signed_url(name, url), msg)
        except Exception as exc:  # HTTPError(4xx/5xx)、超时、连接被拒都算失败
            stats_record(name, False)
            failed.append(f"{name}: {exc}")
            continue
        if channel_ok(name, body):
            done.append(name)
            stats_record(name, True)
            dedupe_remember(key)
        else:
            stats_record(name, False)
            failed.append(f"{name}: HTTP {code} 业务码非 0 {body[:100]}")
    if failed:
        raise DeliveryError("；".join(failed) + f"（已成功：{','.join(done) or '无'}"
                                      f"，跳过重复：{','.join(skipped) or '无'}）")
    summary = "HTTP 200 业务码 0"
    if skipped:
        summary += f"（跳过重复：{','.join(skipped)}）"
    return names, summary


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
        parsed = urllib.parse.urlparse(self.path)
        if not parsed.path.startswith("/alert"):
            self.send_error(404, "only /alert")
            return
        # ?channel=dingtalk：AM 的跨通道路由用它把「飞书死了」只送钉钉
        only = (urllib.parse.parse_qs(parsed.query).get("channel") or [None])[0]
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
            + (f"（只发 {only}）" if only else "")
            + (f"（另有 {extra} 条被 Alertmanager 截断）" if extra else ""))
        if ARGS.dry_run or ARGS.verbose:
            say(text)

        try:
            channel, result = deliver(payload, only=only)
            say(f"[forward] 已投递 {channel}: {result}")
            body = {"delivered": channel, "result": result}
            if "跳过重复：" in result:
                body["skipped"] = result.split("跳过重复：", 1)[1].rstrip("）")
            code = 200
        except DeliveryError as exc:  # 业务码非 0 也算失败，要让 Alertmanager 重试
            say(f"[forward] 投递失败（渠道拒收）：{exc}")
            body = {"delivered": None, "error": str(exc)}
            code = 502
        except Exception as exc:  # 投递失败要让 Alertmanager 知道，它才好重试
            say(f"[forward] 投递失败：{exc}")
            body = {"delivered": None, "error": str(exc)}
            code = 502

        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body, ensure_ascii=False).encode())

    def do_GET(self):
        if self.path.startswith("/metrics"):
            data = render_metrics().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({
            "ok": True,
            "feishu": bool(ARGS.feishu),
            "dingtalk": bool(ARGS.dingtalk),
            "dryRun": ARGS.dry_run,
            "dedupeTtl": DEDUPE_TTL,
            "dedupeFile": DEDUPE_FILE,
            "stats": stats_snapshot(),
        }, ensure_ascii=False).encode())

    def log_message(self, *args):
        pass


def main():
    global ARGS, DEDUPE_TTL, DEDUPE_FILE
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
    parser.add_argument("--dedupe-ttl", type=int, default=DEDUPE_TTL,
                        help="重推同一页时，已成功的渠道在这么多秒内不再重复发（0 = 不去重）")
    parser.add_argument("--dedupe-file", default=DEDUPE_FILE,
                        help="把去重表落到这个文件，重启后仍记得（不填=只在内存里）")
    parser.add_argument("--dry-run", action="store_true", help="只打印翻译结果，不真的发送")
    parser.add_argument("--verbose", action="store_true", help="把翻译后的文本打到控制台")
    ARGS = parser.parse_args()
    DEDUPE_TTL = ARGS.dedupe_ttl
    DEDUPE_FILE = ARGS.dedupe_file
    if DEDUPE_FILE and DEDUPE_TTL > 0:
        restored = dedupe_load(DEDUPE_FILE, DEDUPE_TTL)
        _DEDUPE.update(restored)
        written = dedupe_compact(DEDUPE_FILE, restored)
        print(f"[forward] 去重文件 {DEDUPE_FILE}：恢复 {len(restored)} 条未过期，压缩后写回 {written} 条",
              flush=True)

    if not ARGS.feishu and not ARGS.dingtalk and not ARGS.dry_run:
        print("[forward] 既没有 webhook 也没开 --dry-run，收到的告警只会被记一笔", file=sys.stderr)

    server = ThreadingHTTPServer(("0.0.0.0", ARGS.port), Handler)
    channels = ", ".join(c for c, ok in [("feishu", ARGS.feishu), ("dingtalk", ARGS.dingtalk)] if ok) or "无"
    # 只给配置了的渠道建账：没配的渠道 last_success 恒 0，会让规则天天报警
    stats_init([c for c, ok in [("feishu", ARGS.feishu), ("dingtalk", ARGS.dingtalk)] if ok])
    tail = f"，去重窗口 {DEDUPE_TTL} 秒" if DEDUPE_TTL > 0 else "，未开去重"
    if DEDUPE_FILE and DEDUPE_TTL > 0:
        tail += f"，落盘 {DEDUPE_FILE}"
    print(f"[forward] 监听 :{ARGS.port}，渠道 {channels}"
          f"{'（dry-run）' if ARGS.dry_run else ''}{tail}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[forward] 退出", flush=True)
        return 0


if __name__ == "__main__":
    sys.exit(main())