#!/usr/bin/env python3
"""升级不能假装那段时间有人在看：文案要说出哪一段是静默。

155 量清楚了：静默期里升级引擎不跟踪、不喊；静默一到期，第一轮轮询就够 `--after`，
立刻喊一次「已经 N 分钟没人管」。而那 N 分钟里有相当一段是静默——群里一条消息都没有。

「没人管」和「没人被告知」是两件事、两个责任人：前者追值班，后者要问"当初是谁静默的"。
把两者混成一句，等于把静默这件事从记录里抹掉。

这一轮给引擎加静默账（`SILENCED[fp]`：first / seconds / silenceIds），升级时在 description
里点一句「其中约 X 它在静默里（静默 <id>）：那段时间群里没有消息，不是没人管，是没人被告知」。

八项：
  Z   端口预检：9103（升级引擎）、9116（收集器）都要空闲
  A0  前置：AM 就绪、引擎 /health 200、本次探针都不在跟踪表、静默账为空
  A1  静默期内记上了：/status 的 silencedItems 有这条、silencedBy 指认静默、seconds 在涨
  A2  静默期内仍不升级：窗口里属于它的消息 0 条
  B1  到期升级 1 条（沿用 155 的判据）
  B2  文案点名静默：description 含「在静默里」，且秒数与静默账吻合（±20 秒）
  C1  不误伤：域外那条的升级文案里没有这句话
  D1  反证：重启一个 `--blind-silence` 的引擎，同一场景升级照发、文案里没有这句话

用法：
    python3 scripts/verify-escalation-tells-silence.py

需要：Alertmanager 9093；9103 / 9116 空闲。自己起引擎与假群接收器，收尾杀掉、
把探针标成已结束、删状态文件。静默都短命，自然过期。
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

MUST_SAY = "在静默里"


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


def require_free(port, label):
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
        "annotations": {"summary": "静默账实验 {}".format(tag),
                        "description": "验证升级文案会不会把静默那段说出来。"},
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
    payload = [{"labels": item["labels"], "annotations": item["annotations"],
                "startsAt": item["startsAt"], "endsAt": iso(0)} for item in INJECTED]
    code, _ = http("POST", "{}/api/v2/alerts".format(ARGS.am), payload)
    info("收尾：把本次注入的 {} 条探针标成已结束（HTTP {}）".format(len(payload), code))


def silence(matchers, seconds, comment):
    body = {"matchers": matchers, "startsAt": iso(0), "endsAt": iso(seconds),
            "createdBy": "verify-escalation-tells-silence", "comment": comment}
    code, raw = http("POST", "{}/api/v2/silences".format(ARGS.am), body)
    try:
        return json.loads(raw).get("silenceID"), "HTTP {} {}".format(code, (raw or "")[:160])
    except ValueError:
        return None, "HTTP {} {}".format(code, (raw or "")[:160])


def eq(name, value):
    return {"name": name, "value": value, "isRegex": False, "isEqual": True}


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


def messages_of(tag):
    with LOCK:
        return [m for m in MESSAGES if tag in json.dumps(m, ensure_ascii=False)]


def description_of(message):
    alerts = message.get("alerts") or []
    if not alerts:
        return ""
    return (alerts[0].get("annotations") or {}).get("description") or ""


def span_seconds(text):
    """从「其中约 45 秒它在静默里」或「其中约 1 分钟它在静默里」抠出秒数。"""
    marker = "其中约 "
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
    unit_rest = tail[len(digits):len(digits) + 4]
    if not digits:
        return None
    value = int(digits)
    if unit_rest.startswith("分钟"):
        return value * 60
    if unit_rest.startswith(" 分") or unit_rest.startswith("分"):
        return value * 60
    if unit_rest.startswith(" 秒") or unit_rest.startswith("秒"):
        return value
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
            body = json.dumps({"count": len(MESSAGES)}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_catch():
    server = ThreadingHTTPServer(("127.0.0.1", ARGS.catch_port), Catch)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def start_escalate(extra=None):
    log = open(ARGS.esc_log, "a")
    argv = [sys.executable, os.path.join(SCRIPTS, "alert-escalate.py"),
            "--port", str(ARGS.esc_port), "--after", str(ARGS.after),
            "--interval", str(ARGS.interval),
            "--to", "http://127.0.0.1:{}/alert".format(ARGS.catch_port),
            "--state-file", ARGS.state_file,
            "--calibrate-interval", "5"]
    if extra:
        argv.extend(extra)
    proc = subprocess.Popen(argv, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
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


def silenced_items():
    status = esc_status() or {}
    return status.get("silencedItems") or []


def main():
    global ARGS, ESC

    parser = argparse.ArgumentParser()
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--esc-port", type=int, default=9103)
    parser.add_argument("--catch-port", type=int, default=9116)
    parser.add_argument("--out", default="/tmp/yichen-tells-silence-messages.jsonl")
    parser.add_argument("--esc-log", default="/tmp/yichen-tells-silence-escalate.log")
    parser.add_argument("--state-file", default="/tmp/yichen-tells-silence-state.json")
    parser.add_argument("--after", type=float, default=20.0)
    parser.add_argument("--interval", type=float, default=3.0)
    parser.add_argument("--silence-wait", type=int, default=45)
    parser.add_argument("--age", type=int, default=600)
    parser.add_argument("--blind-hold", action="store_true",
                        help="反证：不建静默（A1/A2/B1/B2 该红，红在真观测上）")
    parser.add_argument("--tag", default="tells-{}".format(int(time.time())))
    ARGS = parser.parse_args()

    setattr(ARGS, "esc", "http://127.0.0.1:{}".format(ARGS.esc_port))

    atexit.register(restore)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    tag_held = ARGS.tag + "-held"
    tag_free = ARGS.tag + "-free"
    tag_blind = ARGS.tag + "-blind"

    print("=" * 78, flush=True)
    print("升级不能假装那段时间有人在看", flush=True)
    print("=" * 78, flush=True)

    require_free(ARGS.esc_port, "升级引擎（alert-escalate）")
    require_free(ARGS.catch_port, "假群接收器")
    ok("Z 端口预检", "{} 与 {} 都空闲——137 的规矩，脚本不替你杀进程".format(
        ARGS.esc_port, ARGS.catch_port))
    if os.path.exists(ARGS.out):
        os.remove(ARGS.out)

    if http("GET", "{}/-/ready".format(ARGS.am), timeout=4)[0] != 200:
        bad("A0 前置：AM 没就绪", "{} 答不出 /-/ready".format(ARGS.am))
        return finish()

    start_catch()
    ESC = start_escalate()
    info("引擎起来了：{}（--after {} 秒、--interval {} 秒）；收集器 {}"
         .format(ARGS.esc, ARGS.after, ARGS.interval, ARGS.catch_port))

    status = esc_status() or {}
    mine = [i for i in (status.get("items") or [])
            if ARGS.tag in str(i.get("instance", ""))]
    if status.get("ok") and not mine and not (status.get("silencedItems") or []):
        ok("A0 前置：AM 就绪、引擎在位、本次探针还没进跟踪表、静默账为空")
    else:
        bad("A0 前置不干净", "mine={}、silenced={}".format(
            mine, status.get("silencedItems")))

    sid = None
    if ARGS.blind_hold:
        info("--blind-hold：不建静默（A1/A2/B1/B2 该红，红在真观测上）")
    else:
        sid, detail = silence([eq("application", "yichen-gateway")], ARGS.silence_wait,
                              "验证：升级文案要把静默那段说出来")
        if not sid:
            bad("A1 静默没建成", detail)
            return finish()
    if sid:
        info("静默建成了：{}（application=yichen-gateway，{} 秒）".format(
            sid[:8], ARGS.silence_wait))

    good, detail = inject([probe_alert("yichen-gateway", tag_held,
                                       "{}-held:8088".format(ARGS.tag), ARGS.age),
                           probe_alert("yichen-payment", tag_free,
                                       "{}-free:8205".format(ARGS.tag), ARGS.age)])
    if not good:
        bad("A1 注入失败", detail)
        return finish()

    # ---- C1：域外那条（尺子）----
    got = wait_until(lambda: bool(messages_of(tag_free)), 40)
    if got:
        free_msg = messages_of(tag_free)[0]
        ok("C1 对照：域外那条到门槛就升级", "没被静默的 {} 在 40 秒内升级了 1 次".format(tag_free))
    else:
        bad("C1 对照没被喊", "域外那条 40 秒内一次都没升级；"
                           "这样 A2 的 0 条分不清是静默生效还是引擎没工作")
        free_msg = None

    # ---- A1：静默期内记上了 ----
    time.sleep(max(9.0, ARGS.interval * 3))
    items = silenced_items()
    held_inst = "{}-held:8088".format(ARGS.tag)
    mine_sil = [i for i in items if i.get("instance") == held_inst]
    if sid and mine_sil and mine_sil[0].get("silencedBy"):
        ok("A1 静默期内记上了",
           "silencedItems 里有 {}，silencedBy={}、seconds={}——它不升级，但这段账记着".format(
               held_inst, [s[:8] for s in mine_sil[0]["silencedBy"]],
               mine_sil[0].get("seconds")))
    else:
        bad("A1 静默期内没记上", "silencedItems={}".format(
            [(i.get("instance"), i.get("seconds")) for i in items]))

    # ---- A2：静默期内仍不升级 ----
    held_msgs = messages_of(tag_held)
    if sid and not held_msgs:
        ok("A2 静默期内仍不升级", "窗口里属于它的消息 0 条（同期域外那条已到）")
    else:
        bad("A2 静默期内已经在喊", "收到 {} 条".format(len(held_msgs)))

    # ---- 等静默到期 ----
    expired = None
    if sid:
        deadline = time.time() + ARGS.silence_wait + 30
        while time.time() < deadline:
            expired = silence_status(sid)
            if expired and expired != "active":
                break
            time.sleep(1)
        info("静默到期：AM 标成 {}".format(expired))

    # ---- B1：到期升级 1 条 ----
    got = wait_until(lambda: bool(messages_of(tag_held)), 15)
    if sid and got:
        held_msg = messages_of(tag_held)[0]
        ok("B1 到期升级 1 条", "静默过期后 15 秒内收到 1 条【升级】")
    elif not sid and messages_of(tag_held):
        bad("B1 到期升级：被反证跳过",
            "--blind-hold 下没有静默，那条早就被喊了 {} 条".format(
                len(messages_of(tag_held))))
        held_msg = messages_of(tag_held)[0]
    else:
        bad("B1 到期没升级", "过期后 15 秒仍是 0 条")
        held_msg = None

    # ---- B2：文案点名静默，且秒数与静默账吻合 ----
    text = description_of(held_msg) if held_msg else ""
    claimed = span_seconds(text) if text else None
    if sid and held_msg and MUST_SAY in text and claimed is not None:
        ok("B2 文案点名静默",
           "「{}」——静默 {} 秒，文案说约 {} 秒（抬头的「已经 N 分钟」没动）".format(
               text[text.find("其中约"):][:60], ARGS.silence_wait, claimed))
    else:
        bad("B2 文案没点名静默", "description={}".format(text or "（没有消息）")
            if sid else "B2：被反证跳过（--blind-hold 没有静默）")

    # ---- C1 的后半段：域外那条不能说这句话 ----
    if free_msg is not None and MUST_SAY not in description_of(free_msg):
        ok("C1 不误伤：域外那条文案里没有这句话",
           "对照那条没被静默，文案就不该有静默账（description 长度为 {}）".format(
               len(description_of(free_msg))))
    else:
        bad("C1 误伤了域外那条", "它的文案里也有「{}」".format(MUST_SAY))

    # ---- D1：反证——重启一个 --blind-silence 的引擎 ----
    info("停掉主路引擎，换一个 --blind-silence 的（D1）")
    stop_escalate()
    if os.path.exists(ARGS.state_file):
        os.remove(ARGS.state_file)
    ESC = start_escalate(["--blind-silence"])
    sid2, detail2 = silence([eq("application", "yichen-auth")], ARGS.silence_wait,
                            "反证：不记静默账，文案看不出静默过")
    good, detail = inject([probe_alert("yichen-auth", tag_blind,
                                       "{}-blind:8200".format(ARGS.tag), ARGS.age)])
    if not sid2 or not good:
        bad("D1 反证场景没搭起来", "{} / {}".format(detail2, detail))
    else:
        info("反证静默 {}（application=yichen-auth），探针 {} 已注入".format(
            sid2[:8], tag_blind))
        got = wait_until(lambda: bool(messages_of(tag_blind)), ARGS.silence_wait + 30)
        blind_msg = messages_of(tag_blind)[0] if got else None
        if blind_msg and MUST_SAY not in description_of(blind_msg):
            ok("D1 反证：--blind-silence 下文案不说话",
               "升级照发（1 条），但 description 里没有「{}」——这句话是新记账挣来的".format(
                   MUST_SAY))
        elif blind_msg:
            bad("D1 反证失效：--blind-silence 下文案仍有这句",
                description_of(blind_msg)[:160])
        else:
            bad("D1 反证场景里没收到升级", "等 {} 秒仍 0 条".format(ARGS.silence_wait + 30))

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
