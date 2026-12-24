#!/usr/bin/env python3
"""消息到了群里，但没人管——135：把"时间"这个维度补上。

134 证明了消息真的到了群：按渠道记账，渠道哑了用另一条喊。可"到了群"和"有人处理"
之间还隔着一层：`repeat_interval: 1h` 只是把同一页再推给同一批人，推一百次也不会
变成"另一个人来看一眼"。半夜三点、值班的人睡着了、消息落在没人看的群里——
消息在，故障在，没有人管。

飞书的群机器人没有 ack，问不到"有没有人看"。所以只能按**时间**升级：一条告警
持续超过阈值还没恢复，就换一个出口、换一套话说一遍。三条规矩缺一不可：

1. 按时间（`now - startsAt`），不按推了几次；
2. 同一个 fingerprint 只升级一次（否则升级本身也变成噪声）；
3. 恢复后清账——再响是**新的**一次故障，应该能再升级一次。

用法（常驻）：

    scripts/alert-escalate.py                       # 监听 :9103，/metrics + /status
    scripts/alert-escalate.py --after 600 --to http://127.0.0.1:9100/alert?channel=dingtalk

运维端点：
    GET /metrics   Prometheus 文本格式（tracked / sent_total / oldest_seconds / polls_total）
    GET /status    JSON：正在跟踪哪些、各自多久、升级过几次
    GET /health    最近一轮轮询成功即 200，连续失败则 503

退出：SIGTERM / SIGINT，退出前不补发任何东西。
"""

import argparse
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 探针不是故障：心跳的 startsAt 永远很早，不排除就会每次轮询都升级一条
# "心跳已经三天没人管"。severity=none 同理（它本来就不是给人处理的）。
PROBE_ALERTS = {"YichenWatchdog"}
PROBE_SEVERITY = {"none"}

ARGS = None
LOCK = threading.Lock()
TRACKED = {}
STATS = {"sent": 0, "polls": 0, "lastPollOk": 0, "lastPollAt": 0.0, "oldest": 0.0}
STOP = threading.Event()


def log(msg):
    stamp = datetime.now().strftime("%H:%M:%S")
    print("[escalate] {} {}".format(stamp, msg), flush=True)


def http_json(url, timeout=10):
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def http_post(url, payload, timeout=10):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as exc:
        return None, str(exc)


def parse_time(text):
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def fingerprint(labels):
    """一条告警的身份：标签全量排序。不用 annotations——AM 会往里补 resolved 时间之类。"""
    parts = ["{}={}".format(k, labels[k]) for k in sorted(labels)]
    return "|".join(parts)


def is_probe(labels):
    return (labels.get("alertname") in PROBE_ALERTS
            or labels.get("severity") in PROBE_SEVERITY)


def fetch_firing():
    """从 AM 拿 active 的告警，返回 [(fp, labels, annotations, age, startsAt)]。"""
    data = http_json("{}/api/v2/alerts".format(ARGS.am))
    now = time.time()
    out = []
    for alert in data or []:
        state = (alert.get("status") or {}).get("state")
        if state != "active":
            continue
        labels = alert.get("labels") or {}
        if is_probe(labels):
            continue
        started = parse_time(alert.get("startsAt"))
        if started is None:
            continue
        age = now - started
        if age < 0:
            # startsAt 在未来：载荷或时钟不对，这种不该拿去升级（否则一升级就是负分钟）
            log("跳过 startsAt 在未来的告警 {}（{:.0f} 秒后）".format(
                labels.get("alertname", "?"), -age))
            continue
        out.append((fingerprint(labels), labels, alert.get("annotations") or {},
                    age, alert.get("startsAt")))
    return out


def escalation_payload(labels, annotations, age, starts_at):
    """升级文案不是"再发一遍同一页"，而是另一句话：它已经多久没人管了。

    alertname 保持原值——人一眼要能对上这是哪条；区分靠 summary 前缀。
    endsAt 给零值：这是"正在发生"，不是恢复。
    """
    minutes = int(age // 60)
    merged = dict(labels)
    merged["escalated"] = "true"
    note = {
        "summary": "【升级】{}".format(annotations.get("summary") or labels.get("alertname", "告警")),
        "description": "{}　这条已经持续 {} 分钟没有恢复，也没有人处理。"
                       "同一页不再重复推给同一批人，换成另一条出口说一遍。".format(
                           annotations.get("description") or "", minutes),
    }
    return {
        "version": "4",
        "status": "firing",
        "alerts": [{
            "status": "firing",
            "labels": merged,
            "annotations": note,
            "startsAt": starts_at,
            "endsAt": "0001-01-01T00:00:00Z",
            "generatorURL": "alert-escalate",
        }],
    }


def poll_once():
    """跑一轮：读 AM、升级该升级的、清掉已经恢复的账。"""
    try:
        firing = fetch_firing()
    except Exception as exc:  # noqa: BLE001
        with LOCK:
            STATS["polls"] += 1
            STATS["lastPollOk"] = 0
            STATS["lastPollAt"] = time.time()
        log("读 AM 失败：{}".format(exc))
        return

    now = time.time()
    seen = set()
    oldest = 0.0
    for fp, labels, annotations, age, starts_at in firing:
        seen.add(fp)
        oldest = max(oldest, age)
        with LOCK:
            entry = TRACKED.get(fp)
            if entry is None:
                TRACKED[fp] = {"first": now, "escalated": 0.0, "absent": 0,
                               "alertname": labels.get("alertname", "?"),
                               "instance": labels.get("instance", ""),
                               "age": age}
                log("开始跟踪 {}（已经 {:.0f} 秒）".format(labels.get("alertname", "?"), age))
                entry = TRACKED[fp]
            entry["absent"] = 0
            entry["age"] = age
            already = entry["escalated"] > 0
        if already or age <= ARGS.after:
            continue
        payload = escalation_payload(labels, annotations, age, starts_at)
        if ARGS.dry_run:
            log("[dry-run] 该升级 {}（{:.0f} 秒）：{} {}".format(
                labels.get("alertname", "?"), age, labels.get("instance", "-"),
                annotations.get("summary", "")))
            with LOCK:
                TRACKED[fp]["escalated"] = now
                STATS["sent"] += 1
            continue
        code, body = http_post(ARGS.to, payload)
        if code in (200, 202, 204):
            with LOCK:
                TRACKED[fp]["escalated"] = now
                STATS["sent"] += 1
            # 日志带 instance：同一条告警名可能落在很多台上，光看名字分不清
            # 升级的到底是哪一台，验证脚本也没法按它数「只升级了一次」。
            log("已升级 {}（{:.0f} 分钟没人管）：{} HTTP {}".format(
                labels.get("alertname", "?"), age / 60.0,
                labels.get("instance", "-"), code))
        else:
            # 不记账：没发出去就不是"升级过了"，下一轮还要再试
            log("升级失败 {}：HTTP {} {}".format(labels.get("alertname", "?"), code,
                                            (body or "")[:120]))

    # 清账：连续 --idle-clear 轮没出现，就当它恢复了
    with LOCK:
        for fp in list(TRACKED):
            if fp in seen:
                continue
            TRACKED[fp]["absent"] += 1
            if TRACKED[fp]["absent"] >= ARGS.idle_clear:
                gone = TRACKED.pop(fp)
                if gone["escalated"] > 0:
                    log("清账（已恢复，升级过）：{}".format(gone["alertname"]))
        STATS["polls"] += 1
        STATS["lastPollOk"] = 1
        STATS["lastPollAt"] = now
        STATS["oldest"] = oldest


def snapshot():
    with LOCK:
        rows = {fp: dict(v) for fp, v in TRACKED.items()}
        stats = dict(STATS)
    return rows, stats


def render_metrics():
    rows, stats = snapshot()
    lines = [
        "# HELP yichen_alert_escalation_tracked 正在跟踪的告警条数",
        "# TYPE yichen_alert_escalation_tracked gauge",
        "yichen_alert_escalation_tracked {}".format(len(rows)),
        "# HELP yichen_alert_escalation_sent_total 升级过几次",
        "# TYPE yichen_alert_escalation_sent_total counter",
        "yichen_alert_escalation_sent_total {}".format(stats["sent"]),
        "# HELP yichen_alert_escalation_oldest_seconds 最老的那条 active 已经多久（没有则 0）",
        "# TYPE yichen_alert_escalation_oldest_seconds gauge",
        "yichen_alert_escalation_oldest_seconds {:.3f}".format(stats["oldest"]),
        "# HELP yichen_alert_escalation_polls_total 轮询次数",
        "# TYPE yichen_alert_escalation_polls_total counter",
        "yichen_alert_escalation_polls_total {}".format(stats["polls"]),
        "# HELP yichen_alert_escalation_last_poll_success 最近一轮读 AM 成功为 1",
        "# TYPE yichen_alert_escalation_last_poll_success gauge",
        "yichen_alert_escalation_last_poll_success {}".format(stats["lastPollOk"]),
    ]
    return "\n".join(lines) + "\n"


def render_status():
    rows, stats = snapshot()
    items = [{
        "alertname": v["alertname"],
        "instance": v["instance"],
        "ageSeconds": round(v["age"], 1),
        "escalatedAt": v["escalated"],
        "absentPolls": v["absent"],
    } for v in rows.values()]
    items.sort(key=lambda x: -x["ageSeconds"])
    return json.dumps({
        "ok": True,
        "pid": os.getpid(),
        "am": ARGS.am,
        "to": ARGS.to,
        "afterSeconds": ARGS.after,
        "intervalSeconds": ARGS.interval,
        "polledAt": stats["lastPollAt"],
        "oldestSeconds": round(stats["oldest"], 1),
        "tracked": len(rows),
        "sent": stats["sent"],
        "items": items,
    }, ensure_ascii=False)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if path == "/metrics":
            self._send(200, render_metrics(), "text/plain; version=0.0.4; charset=utf-8")
        elif path == "/status":
            self._send(200, render_status())
        elif path == "/health":
            _rows, stats = snapshot()
            if stats["lastPollOk"] == 1:
                self._send(200, json.dumps({"ok": True}))
            else:
                self._send(503, json.dumps({"ok": False, "reason": "最近一轮读 AM 失败"}))
        else:
            self._send(404, json.dumps({"ok": False, "reason": "未知路径 {}".format(path)}))


def loop():
    log("开始轮询：AM={}，阈值 {} 秒，每 {} 秒一次，升级发往 {}".format(
        ARGS.am, ARGS.after, ARGS.interval, ARGS.to))
    while not STOP.is_set():
        poll_once()
        STOP.wait(ARGS.interval)


def main():
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9103)
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--to", default="http://127.0.0.1:9100/alert?channel=dingtalk")
    parser.add_argument("--after", type=float, default=600.0,
                        help="持续多少秒还没恢复就升级（默认 600）")
    parser.add_argument("--interval", type=float, default=15.0)
    parser.add_argument("--idle-clear", type=int, default=3,
                        help="连续几轮没见到就当它恢复了（默认 3）")
    parser.add_argument("--dry-run", action="store_true")
    ARGS = parser.parse_args()

    server = ThreadingHTTPServer(("0.0.0.0", ARGS.port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log("监听 0.0.0.0:{}（/metrics /status /health）".format(ARGS.port))

    def stop(_signum, _frame):
        log("收到退出信号")
        STOP.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    loop()
    server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
