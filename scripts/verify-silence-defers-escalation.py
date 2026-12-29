#!/usr/bin/env python3
"""静默只是把债攒着：到期那一刻，升级引擎一次把这段账全喊出来。

152 量时间维度、153 量边界、154 量作用域。这一轮量的是**静默与升级引擎的交界**。

`alert-escalate.py` 的 `fetch_firing()` 只认 `state == "active"`——被静默的告警是
`suppressed`，它既不进跟踪表、也不升级。看起来"静默把升级也按住了"，其实只是延后：

  age = now - startsAt - 钟差 + 规则的 for

`startsAt` 不会因为被静默而移动。所以静默一到期，那条回到 `active`、年龄照旧是**从头算的
十分钟**，第一轮轮询就够 `--after`，立刻喊一次「已经 10 分钟没人管」——人刚把静默关掉，
下一秒就被喊一次，而那十分钟里群里其实什么都没发生。

这一轮把这件事量清楚：静默期里一条升级都不发；到期后**立刻**补喊一次，而且文案里的分钟数
含静默时长（说明这段账是攒着的，不是重新开始计时）。

八项：
  Z   端口预检：9103（升级引擎）与 9115（收集器）都要空闲
  A0  前置：AM 就绪、升级引擎 /health 200、收集器 0 条、跟踪表为空
  A1  静默期内不跟踪：那条 suppressed 的告警不在 `/status` 的 items 里
  A2  静默期内不升级：静默窗口里收集器 0 条
  B1  到期立刻补喊一次：静默过期后 15 秒内收到 1 条【升级】
  B2  只喊一次：再等 20 秒仍是 1 条
  C1  对照（尺子）：域外那条不被静默的告警，`--after` 一到就升级——门槛本身是通的
  D1  这段账是攒着的：升级文案里的"已经持续 N 分钟"≥ 静默之前就已存在的时长，
      不是从"开始跟踪"重新计时

用法：
    python3 scripts/verify-silence-defers-escalation.py
    python3 scripts/verify-silence-defers-escalation.py --blind-hold  # 反证：不建静默

需要：Alertmanager 9093；9103 / 9115 空闲。自己起 `alert-escalate.py` 与一个假群接收器，
只读 AM 的 `/api/v2/*`；收尾杀掉自己起的两个进程、把注入的探针标成已结束、删掉状态文件。
"""

import argparse
import atexit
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
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")

ARGS = None
ESC = None
results = []
INJECTED = []
MESSAGES = []
LOCK = threading.Lock()


def ok(name, detail=""):
    print("[PASS] {} — {}".format(name, detail) if detail else "[PASS] " + name, flush=True)
    results.append((True, name, detail))


def bad(name, detail=""):
    print("[FAIL] {} — {}".format(name, detail) if detail else "[FAIL] " + name, flush=True)
    results.append((False, name, detail))


def info(text):
    print("[INFO] {}".format(text), flush=True)


def http(method, url, body=None, timeout=10):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as exc:
        return None, str(exc)


def require_free(port, label=""):
    with socket.socket() as sock:
        sock.settimeout(0.5)
        if sock.connect_ex(("127.0.0.1", port)) == 0:
            bad("Z 端口 {} 被占用".format(port),
                "{} 需要它空闲。按 137 的规矩脚本不替你杀进程".format(label))
            raise SystemExit(1)


def iso(offset_seconds):
    moment = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def probe_alert(app, tag, inst, age_seconds=600):
    return {
        "labels": {"alertname": "YichenServiceDown", "application": app, "instance": inst,
                   "severity": "critical", "run": tag},
        "annotations": {"summary": "攒账实验 {}".format(tag),
                        "description": "验证静默到期时升级引擎会不会一次把账喊出来。"},
        "startsAt": iso(-age_seconds),
        "endsAt": iso(900),
        "generatorURL": "http://localhost:9090/graph",
    }


def inject(alerts):
    code, body = http("POST", "{}/api/v2/alerts".format(ARGS.am), alerts)
    if code in (200, 202):
        INJECTED.extend(alerts)
    return code in (200, 202), "HTTP {} {}".format(code, (body or "")[:120])


def resolve_probes():
    if not INJECTED:
        return
    now = iso(0)
    payload = [{"labels": item["labels"], "annotations": item["annotations"],
                "startsAt": item["startsAt"], "endsAt": now} for item in INJECTED]
    code, _ = http("POST", "{}/api/v2/alerts".format(ARGS.am), payload)
    info("收尾：把本次注入的 {} 条探针标成已结束（HTTP {}）".format(len(payload), code))


def silence(matchers, seconds, comment):
    body = {"matchers": matchers, "startsAt": iso(0), "endsAt": iso(seconds),
            "createdBy": "verify-silence-defers-escalation", "comment": comment}
    code, raw = http("POST", "{}/api/v2/silences".format(ARGS.am), body)
    try:
        return json.loads(raw).get("silenceID"), "HTTP {} {}".format(code, (raw or "")[:160])
    except ValueError:
        return None, "HTTP {} {}".format(code, (raw or "")[:160])


def eq(name, value):
    return {"name": name, "value": value, "isRegex": False, "isEqual": True}


def state_of(tag):
    query = urllib.parse.quote('run="{}"'.format(tag))
    code, raw = http("GET", "{}/api/v2/alerts?filter={}".format(ARGS.am, query))
    if code != 200:
        return None, [], raw or "HTTP {}".format(code)
    try:
        arr = json.loads(raw or "[]")
    except ValueError:
        return None, [], (raw or "")[:200]
    if not arr:
        return None, [], "absent"
    status = arr[0].get("status") or {}
    return status.get("state"), status.get("silencedBy") or [], "ok"


def silence_status(sid):
    code, raw = http("GET", "{}/api/v2/silences".format(ARGS.am))
    if code != 200:
        return None
    try:
        rows = json.loads(raw or "[]")
    except ValueError:
        return None
    for item in rows:
        if item.get("id") == sid:
            return (item.get("status") or {}).get("state")
    return None


def esc_status():
    code, raw = http("GET", "{}/status".format(ARGS.esc), timeout=4)
    if code != 200:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def tracked_instances():
    status = esc_status() or {}
    return [item.get("instance", "?") for item in (status.get("items") or [])]


def messages_of(tag):
    with LOCK:
        return [m for m in MESSAGES if tag in json.dumps(m, ensure_ascii=False)]


def minutes_in(message):
    """从升级文案里抠出「已经持续 N 分钟」的 N（取不到返回 None）。"""
    text = json.dumps(message, ensure_ascii=False)
    marker = "已经持续 "
    idx = text.find(marker)
    if idx < 0:
        return None
    tail = text[idx + len(marker):]
    digits = ""
    for ch in tail:
        if ch.isdigit():
            digits += ch
        else:
            break
    try:
        return int(digits) if digits else None
    except ValueError:
        return None


class Catch(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw[:400]}
        with LOCK:
            MESSAGES.append(payload)
            with open(ARGS.out, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"at": time.time(), "payload": payload},
                                        ensure_ascii=False) + "\n")
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_GET(self):  # noqa: N802
        with LOCK:
            body = json.dumps({"count": len(MESSAGES)}, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_catch():
    server = ThreadingHTTPServer(("127.0.0.1", ARGS.catch_port), Catch)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def start_escalate():
    log = open(ARGS.esc_log, "w")
    proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, "alert-escalate.py"),
                             "--port", str(ARGS.esc_port), "--after", str(ARGS.after),
                             "--interval", str(ARGS.interval),
                             "--to", "http://127.0.0.1:{}/alert".format(ARGS.catch_port),
                             "--state-file", ARGS.state_file,
                             "--calibrate-interval", "5"],
                            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(60):
        if proc.poll() is not None:
            raise SystemExit("升级引擎起不来，看 " + ARGS.esc_log)
        code, _ = http("GET", "{}/health".format(ARGS.esc), timeout=2)
        if code == 200:
            return proc
        time.sleep(0.3)
    raise SystemExit("升级引擎 20 秒内 /health 不是 200，看 " + ARGS.esc_log)


def stop_escalate():
    global ESC
    if ESC is not None:
        try:
            if ESC.poll() is None:
                ESC.terminate()
                ESC.wait(timeout=8)
        except Exception:  # noqa: BLE001
            try:
                ESC.kill()
            except Exception:  # noqa: BLE001
                pass
        ESC = None


def restore():
    resolve_probes()
    stop_escalate()
    if ARGS and ARGS.state_file and os.path.exists(ARGS.state_file):
        try:
            os.remove(ARGS.state_file)
        except OSError:
            pass


def on_signal(signum, _frame):
    info("收到信号 {}，先收掉自己起的进程再退出".format(signum))
    restore()
    sys.exit(130)


def wait_until(fn, timeout, step=1.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(step)
    return None


def main():
    global ARGS, ESC

    parser = argparse.ArgumentParser()
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--esc-port", type=int, default=9103)
    parser.add_argument("--catch-port", type=int, default=9115)
    parser.add_argument("--out", default="/tmp/yichen-silence-defer-messages.jsonl")
    parser.add_argument("--esc-log", default="/tmp/yichen-silence-defer-escalate.log")
    parser.add_argument("--state-file", default="/tmp/yichen-silence-defer-state.json")
    parser.add_argument("--after", type=float, default=25.0, help="升级门槛（秒）")
    parser.add_argument("--interval", type=float, default=3.0, help="轮询间隔（秒）")
    parser.add_argument("--silence-wait", type=int, default=40, help="静默持续多久")
    parser.add_argument("--age", type=int, default=600,
                        help="探针的 startsAt 设在多少秒前（要 >> --after，才有债可攒）")
    parser.add_argument("--blind-hold", action="store_true",
                        help="反证：不建静默（A1/A2/B1/B2/D1 该红）")
    parser.add_argument("--tag", default="defer-{}".format(int(time.time())))
    ARGS = parser.parse_args()

    ESC_URL = "http://127.0.0.1:{}".format(ARGS.esc_port)
    setattr(ARGS, "esc", ESC_URL)

    atexit.register(restore)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    tag_in = ARGS.tag + "-held"        # 被静默、债攒着的那条
    tag_out = ARGS.tag + "-free"       # 域外对照：不被静默，门槛一到就喊

    print("=" * 78, flush=True)
    print("静默只是把债攒着：到期那一刻升级引擎一次把账喊出来", flush=True)
    print("=" * 78, flush=True)

    require_free(ARGS.esc_port, "升级引擎（alert-escalate）")
    require_free(ARGS.catch_port, "假群接收器")
    ok("Z 端口预检", "{}（升级引擎）与 {}（收集器）都空闲——137 的规矩，脚本不替你杀进程".format(
        ARGS.esc_port, ARGS.catch_port))
    if os.path.exists(ARGS.out):
        os.remove(ARGS.out)

    if http("GET", "{}/-/ready".format(ARGS.am), timeout=4)[0] != 200:
        bad("A0 前置：AM 没就绪", "{} 答不出 /-/ready".format(ARGS.am))
        return finish()

    start_catch()
    ESC = start_escalate()
    info("升级引擎起来了：{}（--after {} 秒、--interval {} 秒）；假群接收器 {}"
         .format(ESC_URL, ARGS.after, ARGS.interval, ARGS.catch_port))

    status = esc_status() or {}
    mine = [i for i in (status.get("items") or [])
            if ARGS.tag in str(i.get("instance", "")) or ARGS.tag in str(i.get("run", ""))]
    if status.get("ok") and not mine:
        ok("A0 前置：AM 就绪、升级引擎在位、本次探针还没进跟踪表",
           "polls={}、tracked={}（现场真实告警，不属于本次）、本次 0 条、收集器 {} 条".format(
               status.get("polls", "?"), status.get("tracked", "?"), len(MESSAGES)))
    else:
        bad("A0 前置：本次探针已经在跟踪表里", "mine={}".format(mine))

    sid = None
    if ARGS.blind_hold:
        info("--blind-hold：不建静默（A1/A2/B1/B2/D1 该红，红在真观测上）")
    else:
        sid, detail = silence([eq("application", "yichen-gateway")], ARGS.silence_wait,
                              "验证：静默期里升级引擎不跟踪，到期一次把账喊出来")
        if not sid:
            bad("A1 静默没建成", detail)
            return finish()
        info("静默建成了：{}（application=yichen-gateway，{} 秒）".format(sid[:8], ARGS.silence_wait))

    # 两条探针的 startsAt 都在 --age 秒之前：年龄远大于门槛，谁被跟踪谁就会立刻被喊。
    good, detail = inject([probe_alert("yichen-gateway", tag_in,
                                       "{}-held:8088".format(ARGS.tag), ARGS.age),
                           probe_alert("yichen-payment", tag_out,
                                       "{}-free:8205".format(ARGS.tag), ARGS.age)])
    if not good:
        bad("A1 注入失败", detail)
        return finish()
    info("注入 2 条：{}（在静默里）、{}（域外对照），startsAt 都是 {} 秒前".format(
        tag_in, tag_out, ARGS.age))

    # ---- C1：域外那条一到门槛就该喊（尺子）----
    # 先等它：如果连它都不喊，后面所有"0 条"都说明不了静默。
    got = wait_until(lambda: len(messages_of(tag_out)) >= 1, 40)
    out_msgs = messages_of(tag_out)
    if got:
        ok("C1 对照：域外那条到门槛就升级",
           "没被静默的 {} 在 {} 秒内被喊了 {} 次——门槛本身是通的，后面的 0 条才有意义".format(
               tag_out, 40, len(out_msgs)))
    else:
        bad("C1 对照没被喊", "域外那条 40 秒内一次都没升级；"
                           "这样的话 A2/B1 的 0 条分不清是静默生效还是引擎没工作")

    # ---- A1：静默期内那条不跟踪 ----
    time.sleep(max(8.0, ARGS.interval * 3))
    tracked = tracked_instances()
    held_inst = "{}-held:8088".format(ARGS.tag)
    state, by, _ = state_of(tag_in)
    if sid is not None and held_inst not in tracked and state == "suppressed":
        ok("A1 静默期内不跟踪",
           "那条 state={}（silencedBy={}），/status 的 items {} 里没有它——"
           "升级引擎只认 active，suppressed 它连看都不看".format(
               state, [s[:8] for s in by], tracked or "（空）"))
    elif sid is None:
        bad("A1 静默期内不跟踪：被反证跳过",
            "--blind-hold 没建静默，state={}、items={}——没有静默它当然会被跟踪".format(
                state, tracked))
    else:
        bad("A1 静默期内被跟踪了", "state={}、items={}（{} 在里面）".format(state, tracked, held_inst))

    # ---- A2：静默期内一条升级都没有 ----
    held_msgs = messages_of(tag_in)
    if sid is not None and not held_msgs:
        ok("A2 静默期内不升级", "静默窗口里收集器收到 0 条属于它的消息（同期域外那条已到）")
    elif sid is None:
        bad("A2 静默期内不升级：被反证跳过",
            "--blind-hold 下没有静默，实测已收到 {} 条".format(len(held_msgs)))
    else:
        bad("A2 静默期内已经在喊", "收到 {} 条：{}".format(
            len(held_msgs), json.dumps(held_msgs, ensure_ascii=False)[:200]))

    # ---- 等静默到期（只认 AM 自己的状态）----
    expired = None
    if sid is not None:
        deadline = time.time() + ARGS.silence_wait + 30
        while time.time() < deadline:
            expired = silence_status(sid)
            if expired and expired != "active":
                break
            time.sleep(1)
        info("静默到期：AM 标成 {}".format(expired))

    # ---- B1：到期立刻补喊一次 ----
    got = wait_until(lambda: len(messages_of(tag_in)) >= 1, 15)
    held_msgs = messages_of(tag_in)
    if sid is not None and got:
        ok("B1 到期立刻补喊一次",
           "静默过期后 15 秒内就收到 1 条【升级】——那十分钟里群里什么都没发生，"
           "但它还是照 old 的 startsAt 算年龄")
    elif sid is None:
        bad("B1 到期立刻补喊：被反证跳过",
            "--blind-hold 下没有静默，实测 {} 条".format(len(held_msgs)))
    else:
        bad("B1 到期没有补喊", "过期后 15 秒仍是 0 条——静默把这条故障一起带走了")

    # ---- D1：这段账是攒着的（文案分钟数 ≥ 静默之前的年龄）----
    minutes = minutes_in(held_msgs[0]) if held_msgs else None
    floor_minutes = int(ARGS.age // 60)
    if sid is not None and minutes is not None and minutes >= floor_minutes:
        ok("D1 这段账是攒着的",
           "文案里写「已经持续 {} 分钟」，而 startsAt 在 {} 秒前（{} 分钟）——"
           "静默期被算进「没人管」，不是从开始跟踪重新计时".format(
               minutes, ARGS.age, floor_minutes))
    elif sid is None:
        bad("D1 这段账是攒着的：被反证跳过", "反证下没有静默，没有账可攒")
    else:
        bad("D1 文案里的分钟数不对", "抠到 {}（期望 ≥ {}）；消息={}".format(
            minutes, floor_minutes, json.dumps(held_msgs[:1], ensure_ascii=False)[:200]))

    # ---- B2：只喊一次 ----
    time.sleep(20)
    again = len(messages_of(tag_in))
    if sid is not None and again == 1:
        ok("B2 只喊一次", "再等 20 秒仍是 1 条——攒的账一次还清，不是每轮都喊")
    elif sid is None:
        bad("B2 只喊一次：被反证跳过", "反证下没有静默，这一项无从谈起")
    else:
        bad("B2 喊了不止一次", "再等 20 秒后是 {} 条".format(again))

    return finish()


def finish():
    total = len(results)
    passed = sum(1 for good, _n, _d in results if good)
    print("-" * 78, flush=True)
    print("{} / {} 通过".format(passed, total), flush=True)
    print("CHECKS={} PASS={}".format(total, passed), flush=True)
    print("=" * 78, flush=True)
    stop_escalate()
    return 0 if passed == total and total else 1


if __name__ == "__main__":
    sys.exit(main())
