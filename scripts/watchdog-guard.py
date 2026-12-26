#!/usr/bin/env python3
"""心跳断了，谁去喊人——一个真的会喊的外人。

130 证明了 Prometheus 停掉时群里静默；131 补了心跳（`YichenWatchdog` 每分钟推到
宿主机 :9101）和“心跳里必须带一个会走的数字”。但 :9101 那头**没有任何东西在听**：
心跳落进一个哑的落盘器，链路断了也没人喊——等于把死信接收端放在了死人手里。

这个进程就是那个“外人”。它坐在 :9101 上冒充接收端，做的只有两件事：

1. 记下最后一次心跳里那个**评估时刻**（131 的成果，不是“最后一次收到”的时间）。
2. 这个时刻超过 `--max-gap` 秒没往前走，就**绕过 Alertmanager 和 Prometheus**，
   直接把一条 `YichenAlertPipelineDead` 推到群适配器（:9100）。

`gap = 现在 - 评估时刻` 是个减法，两头来自**两台机器**（本机 / Prometheus 那台）。减法能是
负数，而 `gap > max_gap` 对负数永远不成立——对方的钟快一分钟，这个看门人就永远 ok，
断链时还会推一条“心跳恢复：落后 -60 秒”（142 实测）。所以还有第三条：

3. `gap < -(--clock-slack)` 就判 alarm：判据已经失去判别力，必须说出来，不能装成链路正常。

绕过是刻意的：这条通知的存在意义就是“告警链路断了”，再经 AM 转发等于让病人自己
开诊断书。B3 断言：AM 里查不到这条告警。

`--naive` 是反证用的退化模式：只看“最后一次收到心跳的时间”，不看内容里的时刻。
它和默认模式吃同一份心跳、跑同一段暂停，区别只有判据——D1 把两种结果摆在一起。

用法：
    python3 scripts/watchdog-guard.py                       # 起在 :9101，默认判据
    python3 scripts/watchdog-guard.py --port 9102 --naive    # 反证实例
    curl -s 127.0.0.1:9101/status                            # 看它现在怎么想

注意：它是常驻进程，不起后台线程做重活，判断循环 2 秒一拍。

绑定地址是 0.0.0.0 而不是 127.0.0.1——这不是随手写的。心跳是 Alertmanager
**从容器里**推过来的：compose 给 AM 配的是 host.docker.internal:host-gateway。
Mac 的 Docker Desktop 把这个名字转发到宿主 loopback，所以绑 127.0.0.1 本地照样能进；
Linux runner 上 host-gateway 是 docker0 网关（172.17.0.1），连宿主 127.0.0.1 直接被拒。
132 头三次推 CI 都是 0 条心跳，本地 8/8 全绿，差的就是这一个字节——同类脚本
（alert-sink.py / alert-forward.py）一直绑 0.0.0.0，只有新写的这个绑了 loopback。
验证脚本的 A0 专门从**非 loopback 地址**灌一条心跳，就是为了让这个错再犯时立刻变红。
"""

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ARGS = None
STATE = {
    "skew": 0.0,             # 本机 - Prometheus 的钟差（校准值）
    "calibratedAt": None,    # 上一次校准成功的时刻（None = 从没成功）
    "calibrateErr": "",      # 上一次校准失败的原因
    "state": "starting",
    "lastBeatAt": None,      # 最后一次收到心跳的本地时刻
    "lastStamp": None,       # 心跳里带的评估时刻（epoch 秒）
    "gap": None,             # 判据用的“落后多少秒”
    "beats": 0,
    "sent": 0,               # 发出去的通知条数（firing + resolved）
    "lastSendAt": None,
    "note": "",
}
LOCK = threading.Lock()
STARTED = time.time()

STAMP_RE = re.compile(r"(-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)")


def say(text):
    print("[guard] {}".format(text), flush=True)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_stamp(alert):
    """从心跳的注解里抓出评估时刻。抓不到返回 None——那说明上游退化了。"""
    for value in (alert.get("annotations") or {}).values():
        hit = STAMP_RE.search(str(value))
        if hit:
            try:
                return float(hit.group(1))
            except ValueError:
                continue
    return None


def post_forward(status, description):
    now = time.time()
    start = datetime.fromtimestamp(now, tz=timezone.utc)
    alert = {
        "status": status,
        "labels": {
            "alertname": "YichenAlertPipelineDead",
            "severity": "critical",
            "application": "yichen-monitoring",
            "instance": "watchdog-guard",
            "bot": "true",
        },
        "annotations": {
            "summary": "告警链路心跳断了——这条不经过 Alertmanager",
            "description": description,
        },
        "startsAt": iso(start),
        "endsAt": iso(start) if status == "resolved" else "0001-01-01T00:00:00Z",
        "generatorURL": "watchdog-guard",
    }
    body = json.dumps({"version": "4", "status": status, "alerts": [alert]},
                      ensure_ascii=False).encode()
    req = urllib.request.Request(ARGS.forward, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            code = resp.status
    except (urllib.error.URLError, OSError) as exc:
        say("推群失败：{}".format(exc))
        return False
    with LOCK:
        STATE["sent"] += 1
        STATE["lastSendAt"] = datetime.now().isoformat(timespec="seconds")
    say("已推群 {}：{}（HTTP {}）".format(status, description[:60], code))
    return True


def measure_skew(base):
    """问 Prometheus 那边现在几点，返回 (它比本机快多少秒, 往返秒, 错误)。

    `time()` 是 scalar：`data.result` 形如 [时间戳, "值"]，值在 [1]。
    这条请求发向**被保护的那个 Prometheus**——它停掉时这里必然失败，所以调用方必须能退化。
    """
    t0 = time.time()
    url = "{}/api/v1/query?query=time%28%29".format(base.rstrip("/"))
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
        t1 = time.time()
        prom = float(body["data"]["result"][1])
        return prom - (t0 + t1) / 2, t1 - t0, ""
    except (urllib.error.URLError, OSError, KeyError, IndexError,
            TypeError, ValueError) as exc:
        return None, 0.0, "{}: {}".format(type(exc).__name__, exc)


def calibrate_loop():
    """定期校准。量不到就保留上一次的值——但要让 out 面看得见它过期了。"""
    while True:
        if ARGS.inject_skew is not None:
            # 反证：本机的钟差永远接近 0（143 实测 +0.00x 秒），不造一个非零值就证明不了
            # "校准真的进了判据"。这个开关只改校准值，不碰别的。
            with LOCK:
                STATE["skew"] = ARGS.inject_skew
                STATE["calibratedAt"] = time.time()
                STATE["calibrateErr"] = ""
            time.sleep(ARGS.calibrate_interval)
            continue
        skew, rtt, err = measure_skew(ARGS.prom)
        with LOCK:
            if skew is None:
                STATE["calibrateErr"] = err
                say("校准失败（保留上次 {:+.3f} 秒）：{}".format(STATE["skew"], err[:80]))
            else:
                STATE["skew"] = skew
                STATE["calibratedAt"] = time.time()
                STATE["calibrateErr"] = ""
                say("校准完成：两机时钟差 {:+.3f} 秒（往返 {:.0f}ms）".format(skew, rtt * 1000))
        time.sleep(ARGS.calibrate_interval)


def judge():
    """算一次“现在算不算断”，返回 (state, gap, 说明)。"""
    now = time.time()
    with LOCK:
        last_beat = STATE["lastBeatAt"]
        last_stamp = STATE["lastStamp"]
        naive = ARGS.naive
        skew = 0.0 if (ARGS.blind_calibrate or ARGS.naive) else STATE["skew"]
        calibrated_at = STATE["calibratedAt"]
        calib_err = STATE["calibrateErr"]
        calib_age = None if calibrated_at is None else now - calibrated_at

    if naive:
        anchor = last_beat
        what = "最后一次收到心跳"
    else:
        anchor = last_stamp
        what = "心跳里的评估时刻"

    # 校准值过期就说明判据已经不知道两台机器差多少了。只判"曾经成功、后来过期"：
    # 从没成功过（比如 Prometheus 一直没起来）时不硬报，按 0 处理并在 note 里写明。
    if not ARGS.naive and calib_age is not None and calib_age > ARGS.calibrate_stale:
        return "alarm", calib_age, (
            "校准 {:.0f} 秒没更新（上限 {:.0f}）——判据已经不知道两台机器差多少，"
            "校准源 {} 的最新错误：{}").format(
                calib_age, ARGS.calibrate_stale, ARGS.prom, (calib_err or "无")[:60])

    if anchor is None:
        # 从没收到过：给一个宽限期，别刚起来就喊
        waited = now - STARTED
        if waited > ARGS.grace:
            return "alarm", waited, "启动 {:.0f} 秒仍没收到任何心跳（可能是断在它起来之前）".format(waited)
        return "starting", waited, "等第一条心跳（宽限 {:.0f} 秒）".format(ARGS.grace)

    gap = now - anchor - skew
    if gap < -ARGS.clock_slack:
        # gap 是个减法：现在（本机）减去评估时刻（Prometheus 那台）。两台钟差一分钟，
        # gap 就常年为负，而 `gap > max_gap` 对负数永远不成立——防线哑掉时不报错，
        # 只报"落后 -60 秒"，还会把断链翻成"心跳恢复"（142 实测）。
        # 这时判据已经没有判别力，唯一正确的动作是把这件事说出来。
        return "alarm", gap, "{}在未来 {:.1f} 秒（容差 {:.0f}）——两机时钟不同步，判据已失效".format(
            what, -gap, ARGS.clock_slack)
    if gap > ARGS.max_gap:
        return "alarm", gap, "{}落后 {:.1f} 秒（上限 {:.0f}）".format(what, gap, ARGS.max_gap)
    tail = ""
    if not ARGS.naive:
        tail = "；钟差 {:+.3f} 秒".format(skew)
        if calib_age is None:
            if ARGS.blind_calibrate:
                tail += "（未校准：--blind-calibrate）"
            else:
                tail += "（从未校准成功：{}）".format((calib_err or "还没问过")[:40])
        else:
            tail += "（校准 {:.0f} 秒前）".format(calib_age)
    return "ok", gap, "{}落后 {:.1f} 秒{}".format(what, gap, tail)


def check_loop():
    while True:
        try:
            state, gap, note = judge()
            with LOCK:
                previous = STATE["state"]
                STATE["state"] = state
                STATE["gap"] = round(gap, 1) if gap is not None else None
                STATE["note"] = note
            if state == "alarm" and previous != "alarm":
                post_forward("firing", note)
            elif state == "ok" and previous == "alarm":
                post_forward("resolved", "心跳恢复：" + note)
        except Exception as exc:  # noqa: BLE001
            say("判断循环异常：{}: {}".format(type(exc).__name__, exc))
        time.sleep(ARGS.interval)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003
        return

    def do_POST(self):
        if not self.path.startswith("/alert"):
            self.send_error(404, "only /alert")
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            say("收到非法 JSON：{}".format(exc))
            self.send_error(400, "invalid json")
            return
        beats = 0
        for alert in payload.get("alerts") or []:
            if (alert.get("labels") or {}).get("alertname") != "YichenWatchdog":
                continue
            beats += 1
            stamp = parse_stamp(alert)
            with LOCK:
                STATE["lastBeatAt"] = time.time()
                STATE["beats"] += 1
                if stamp is not None:
                    STATE["lastStamp"] = stamp
        if beats:
            with LOCK:
                say("收到心跳 {} 条（累计 {}，评估时刻 {}）".format(
                    beats, STATE["beats"], STATE["lastStamp"]))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def do_GET(self):
        if self.path.startswith("/metrics"):
            self.write_metrics()
            return
        if not self.path.startswith("/status"):
            self.send_error(404, "only /status or /metrics")
            return
        with LOCK:
            body = dict(STATE)
            body.update({
                "naive": ARGS.naive,
                "maxGap": ARGS.max_gap,
                "skew": round(STATE["skew"], 3),
                "blindCalibrate": ARGS.blind_calibrate,
                "calibrateErr": STATE["calibrateErr"][:120],
                "calibrateAge": (None if STATE["calibratedAt"] is None
                                 else round(time.time() - STATE["calibratedAt"], 1)),
                "grace": ARGS.grace,
                "bind": ARGS.bind,
                "sinceStart": round(time.time() - STARTED, 1),
            })
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def write_metrics(self):
        """把自己交给 Prometheus 抓——这是与心跳互补的那一半。

        132 的心跳只解决"上游死了谁喊"：guard 绕过 AM 直接推群。可 guard 自己一死，
        链条 `Prometheus → AM → guard → 群` 就断在最后一跳，群里一片安静，和 130 一模一样。
        这里暴露几个指标，让 Prometheus 的 `up{job="watchdog-guard"}` 来回答"它还在不在"。
        """
        with LOCK:
            state = STATE["state"]
            beats = STATE["beats"]
            gap = STATE["gap"]
            stamp = STATE["lastStamp"]
            sent = STATE["sent"]
        lines = [
            "# HELP yichen_watchdog_state 当前判据状态，值为 1 的那个就是它现在的状态",
            "# TYPE yichen_watchdog_state gauge",
        ]
        for name in ("starting", "ok", "alarm"):
            lines.append('yichen_watchdog_state{{state="{}"}} {}'.format(
                name, 1 if state == name else 0))
        lines += [
            "# HELP yichen_watchdog_beats_total 收到的心跳条数（累计）",
            "# TYPE yichen_watchdog_beats_total counter",
            "yichen_watchdog_beats_total {}".format(beats),
            "# HELP yichen_watchdog_gap_seconds 评估时刻落后多少秒；NaN 表示还没收到过心跳",
            "# TYPE yichen_watchdog_gap_seconds gauge",
            # 哨兵不能再是 -1：一台跑快一秒的钟算出来的 gap 恰好也是 -1，"还没收到过"
            # 和"两机差一秒"就分不开了（142）。NaN 不在合法值域里，负数一眼可疑。
            "yichen_watchdog_gap_seconds {}".format("NaN" if stamp is None or gap is None else gap),
            "# HELP yichen_watchdog_skew_seconds 本机与 Prometheus 的钟差，判据在减它",
            "# TYPE yichen_watchdog_skew_seconds gauge",
            "yichen_watchdog_skew_seconds {}".format(round(STATE["skew"], 3)),
            "# HELP yichen_watchdog_calibrated_age_seconds 钟差校准值多久没更新；NaN 表示从没成功",
            "# TYPE yichen_watchdog_calibrated_age_seconds gauge",
            "yichen_watchdog_calibrated_age_seconds {}".format(
                "NaN" if STATE["calibratedAt"] is None
                else round(time.time() - STATE["calibratedAt"], 1)),
            "# HELP yichen_watchdog_sent_total 推给群适配器的通知条数（firing + resolved）",
            "# TYPE yichen_watchdog_sent_total counter",
            "yichen_watchdog_sent_total {}".format(sent),
        ]
        data = ("\n".join(lines) + "\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main():
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9101)
    parser.add_argument("--bind", default="0.0.0.0",
                        help="监听地址。默认 0.0.0.0：心跳从 AM 容器经 host-gateway 进来，"
                             "Linux 上源地址不是 loopback，绑 127.0.0.1 会一条都收不到")
    parser.add_argument("--max-gap", type=float, default=120.0,
                        help="评估时刻落后超过这么多秒就判断链（实测正常状态内容滞后 47~72 秒，取 1.7 倍余量）")
    parser.add_argument("--prom", default=os.environ.get("PROM", "http://127.0.0.1:9090"),
                        help="校准源。问它的 time() 得到两机钟差——它同时也是本进程要保护的"
                             "那个对象，所以它不可达时必须能退化（见 --calibrate-stale）")
    parser.add_argument("--calibrate-interval", type=float, default=60.0,
                        help="多久量一次钟差。别调太短：Prometheus 的 HTTP 接口不是给高频探测用的")
    parser.add_argument("--calibrate-stale", type=float, default=300.0,
                        help="校准值超过这么多秒没更新就判 alarm——判据已经不知道两台机器差多少")
    parser.add_argument("--inject-skew", type=float, default=None,
                        help="反证用：把钟差强制成这个值（不真去问 Prometheus），看判据怎么变")
    parser.add_argument("--blind-calibrate", action="store_true",
                        help="反证用：不校准，钟差按 0 算（142 之前的老行为）")
    parser.add_argument("--clock-slack", type=float, default=5.0,
                        help="允许评估时刻比本机快多少秒（两机时钟的正常抖动）。超过就判 alarm："
                             "此刻判据已经失去判别力，不吭声等于装成链路正常")
    parser.add_argument("--grace", type=float, default=240.0,
                        help="启动后等第一条心跳的宽限。别调小：宽限期内收不到第一拍，"
                             "分不清是「链路断在它起来之前」还是「AM 首包还没到」，"
                             "而 132 头三次推 CI 就是在宽限期上误报了")
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--forward", default="http://127.0.0.1:9100/alert")
    parser.add_argument("--naive", action="store_true",
                        help="反证用：只看最后一次收到的时间，不看内容里的时刻")
    ARGS = parser.parse_args()

    if ARGS.naive:
        say("退化模式：只看「有没有收到」，不看内容——AM 念旧时它会被骗")
    if ARGS.inject_skew is not None:
        say("反证模式：钟差强制 {:+.1f} 秒（不去问 {}）".format(ARGS.inject_skew, ARGS.prom))
        threading.Thread(target=calibrate_loop, daemon=True).start()
    elif ARGS.blind_calibrate:
        say("反证模式：不校准钟差，gap 按 0 偏置判（142 之前的老行为）")
    else:
        threading.Thread(target=calibrate_loop, daemon=True).start()
    threading.Thread(target=check_loop, daemon=True).start()

    server = ThreadingHTTPServer((ARGS.bind, ARGS.port), Handler)
    say("监听 {}:{}，判据={}，上限 {:.0f} 秒、容差 -{:.0f} 秒，校准源 {}（每 {:.0f} 秒，"
        "{:.0f} 秒不更新就喊），推 {}".format(
            ARGS.bind, ARGS.port, "收到时间" if ARGS.naive else "评估时刻",
            ARGS.max_gap, ARGS.clock_slack, "关" if ARGS.blind_calibrate else ARGS.prom,
            ARGS.calibrate_interval, ARGS.calibrate_stale, ARGS.forward))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        say("退出")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
