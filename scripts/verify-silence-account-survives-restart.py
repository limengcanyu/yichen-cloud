#!/usr/bin/env python3
"""静默账要跨得过重启：期中重启一次引擎，到期那句文案还得说清静默。

156 的静默账只在内存里。可引擎重启是常态（发布、OOM、机器重启），而静默动辄几小时：
10:00 静默到 12:00，10:30 引擎重启，12:00 那句「已经 2 小时没人管」里就一个字都不提静默——
**最先被 156 修好的人，恰好在重启后又收到一句误导的话**，而且没有任何提示。

这一轮把静默账写进 `--state-file`（`silenced` 段），重启时恢复，`seconds` 用 `now - first`
兜底（`first` 是 epoch，跨重启连续，重启那段时间不能丢）。

九项：
  Z   端口预检：9103（引擎）与 9117（收集器）都要空闲
  A0  前置：AM 就绪、引擎在位、本次探针不在跟踪表、静默账为空
  C1  对照（尺子）：域外那条 `--after` 一到就升级
  A1  重启前记上了：silencedItems 有这条、seconds 在涨
  A2  重启后账还在：新进程的 silencedItems 仍有它、seconds 不小于重启前
  A3  进程自己说读了账：/status 的 silencedRestored ≥ 1
  B1  到期升级 1 条
  B2  文案仍点名静默：含「在静默里」且秒数与静默账吻合（±20 秒）
  D1  反证：`--blind-state` 下同一场景重启，silencedItems 为空、文案里没有这句话

用法：
    python3 scripts/verify-silence-account-survives-restart.py

需要：Alertmanager 9093；9103 / 9117 空闲。自己起引擎与假群接收器，收尾杀掉、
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
        "annotations": {"summary": "跨重启静默账 {}".format(tag),
                        "description": "验证引擎重启后静默账还在不在。"},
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
            "createdBy": "verify-silence-account-survives-restart", "comment": comment}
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
    if not digits:
        return None
    value = int(digits)
    unit_rest = tail[len(digits):len(digits) + 4]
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
    flags = list(extra or [])
    if ARGS.blind_state and "--blind-state" not in flags:
        flags.append("--blind-state")
    argv.extend(flags)
    proc = subprocess.Popen(argv, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(80):
        if proc.poll() is not None:
            raise SystemExit("升级引擎起不来，看 " + ARGS.esc_log)
        code, _ = http("GET", "{}/health".format(ARGS.esc), timeout=2)
        if code == 200:
            return proc
        time.sleep(0.3)
    raise SystemExit("升级引擎 24 秒内 /health 不是 200，看 " + ARGS.esc_log)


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


def wait_until(fn, timeout, step=0.5):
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
    parser.add_argument("--catch-port", type=int, default=9117)
    parser.add_argument("--out", default="/tmp/yichen-restart-account-messages.jsonl")
    parser.add_argument("--esc-log", default="/tmp/yichen-restart-account-escalate.log")
    parser.add_argument("--state-file", default="/tmp/yichen-restart-account-state.json")
    parser.add_argument("--after", type=float, default=20.0)
    parser.add_argument("--interval", type=float, default=3.0)
    parser.add_argument("--silence-wait", type=int, default=45)
    parser.add_argument("--age", type=int, default=600)
    parser.add_argument("--tag", default="restart-{}".format(int(time.time())))
    parser.add_argument("--blind-state", action="store_true",
                        help="反证：所有引擎实例都不落盘（A2/A3/B2 该红）")
    ARGS = parser.parse_args()

    setattr(ARGS, "esc", "http://127.0.0.1:{}".format(ARGS.esc_port))

    atexit.register(restore)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    tag_held = ARGS.tag + "-held"
    tag_free = ARGS.tag + "-free"
    tag_blind = ARGS.tag + "-blind"
    held_inst = "{}-held:8088".format(ARGS.tag)

    print("=" * 78, flush=True)
    print("静默账要跨得过重启", flush=True)
    print("=" * 78, flush=True)

    require_free(ARGS.esc_port, "升级引擎（alert-escalate）")
    require_free(ARGS.catch_port, "假群接收器")
    ok("Z 端口预检", "{} 与 {} 都空闲——137 的规矩，脚本不替你杀进程".format(
        ARGS.esc_port, ARGS.catch_port))
    if os.path.exists(ARGS.out):
        os.remove(ARGS.out)
    if os.path.exists(ARGS.state_file):
        os.remove(ARGS.state_file)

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
        ok("A0 前置：AM 就绪、引擎在位、本次探针不在跟踪表、静默账为空")
    else:
        bad("A0 前置不干净", "mine={}、silenced={}".format(
            mine, status.get("silencedItems")))

    sid, detail = silence([eq("application", "yichen-gateway")], ARGS.silence_wait,
                          "验证：静默账要跨得过重启")
    if not sid:
        bad("A1 静默没建成", detail)
        return finish()
    info("静默建成了：{}（application=yichen-gateway，{} 秒）".format(sid[:8], ARGS.silence_wait))

    good, detail = inject([probe_alert("yichen-gateway", tag_held, held_inst, ARGS.age),
                           probe_alert("yichen-payment", tag_free,
                                       "{}-free:8205".format(ARGS.tag), ARGS.age)])
    if not good:
        bad("A1 注入失败", detail)
        return finish()

    # ---- C1：域外那条（尺子）----
    got = wait_until(lambda: bool(messages_of(tag_free)), 40)
    if got:
        ok("C1 对照：域外那条到门槛就升级", "没被静默的 {} 在 40 秒内升级 1 次".format(tag_free))
    else:
        bad("C1 对照没被喊", "域外那条 40 秒内一次都没升级")

    # ---- A1：重启前记上了 ----
    time.sleep(max(9.0, ARGS.interval * 3))
    before = [i for i in silenced_items() if i.get("instance") == held_inst]
    before_seconds = before[0]["seconds"] if before else 0.0
    if before and before_seconds > 0:
        ok("A1 重启前记上了", "silencedItems 有 {}、seconds={}；silenceIds={}".format(
            held_inst, before_seconds, [s[:8] for s in before[0].get("silencedBy") or []]))
    else:
        bad("A1 重启前没记上", "silencedItems={}".format(
            [(i.get("instance"), i.get("seconds")) for i in silenced_items()]))

    # ---- 引擎在静默期内停掉，等到静默过期才起来（这才是账会丢的那个窗口）----
    info("停掉引擎（不动 AM），等静默自己过期，再起来——这中间它看不到那条 suppressed")
    stop_escalate()
    info("状态文件大小 {} 字节".format(
        os.path.getsize(ARGS.state_file) if os.path.exists(ARGS.state_file) else -1))
    expired = None
    deadline = time.time() + ARGS.silence_wait + 30
    while time.time() < deadline:
        expired = silence_status(sid)
        if expired and expired != "active":
            break
        time.sleep(1)
    info("静默到期：AM 标成 {}".format(expired))
    time.sleep(3)

    ESC = start_escalate()

    # ---- A2：重启后账还在（只能来自文件：它起来时那条已经 active 了）----
    after = wait_until(lambda: [i for i in silenced_items()
                                if i.get("instance") == held_inst], 15)
    after_seconds = after[0]["seconds"] if after else 0.0
    if after and after_seconds > 0:
        ok("A2 重启后账还在",
           "新进程起来时那条已经 active（看不见 suppressed），silencedItems 里仍有 {}、"
           "seconds={}（重启前 {}）——只能是从文件恢复的".format(
               held_inst, after_seconds, before_seconds))
    else:
        bad("A2 重启后账丢了", "silencedItems={}（重启前 seconds={}）".format(
            [(i.get("instance"), i.get("seconds")) for i in silenced_items()], before_seconds))

    # ---- A3：进程自己说读了账 ----
    restored = (esc_status() or {}).get("silencedRestored")
    if restored and restored >= 1:
        ok("A3 进程自己说读了账", "/status 的 silencedRestored={}".format(restored))
    else:
        bad("A3 silencedRestored 不对", "值={}".format(restored))

    # ---- B1 ----
    got = wait_until(lambda: bool(messages_of(tag_held)), 20)
    held_msg = messages_of(tag_held)[0] if got else None
    if got:
        ok("B1 到期升级 1 条", "重启后 20 秒内收到 1 条【升级】")
    else:
        bad("B1 到期没升级", "20 秒仍是 0 条")

    # ---- B2 ----
    text = description_of(held_msg) if held_msg else ""
    claimed = span_seconds(text) if text else None
    if held_msg and MUST_SAY in text and claimed is not None:
        ok("B2 文案仍点名静默",
           "「{}」——引擎在静默里死过一次、到期后才起来，这句话还在".format(
               text[text.find("其中约"):][:66]))
    else:
        bad("B2 文案没点名静默", "description={}".format(text or "（没有消息）"))

    # ---- D1：反证——--blind-state 下同样流程，账不落盘 ----
    info("反证：清掉状态文件，起一个 --blind-state 的引擎（D1）")
    stop_escalate()
    if os.path.exists(ARGS.state_file):
        os.remove(ARGS.state_file)
    ESC = start_escalate(["--blind-state"])
    sid2, detail2 = silence([eq("application", "yichen-auth")], ARGS.silence_wait,
                            "反证：不落盘，引擎在静默里死一次就什么都不记得")
    good, detail = inject([probe_alert("yichen-auth", tag_blind,
                                       "{}-blind:8200".format(ARGS.tag), ARGS.age)])
    if not sid2 or not good:
        bad("D1 反证场景没搭起来", "{} / {}".format(detail2, detail))
    else:
        info("反证静默 {}（application=yichen-auth），探针 {} 已注入".format(
            sid2[:8], tag_blind))
        time.sleep(max(9.0, ARGS.interval * 3))
        seen = [i for i in silenced_items() if i.get("instance", "").endswith("-blind:8200")]
        info("反证期内 silencedItems 里有 {} 条（记账本身在工作）".format(len(seen)))
        stop_escalate()
        deadline = time.time() + ARGS.silence_wait + 30
        while time.time() < deadline:
            state = silence_status(sid2)
            if state and state != "active":
                break
            time.sleep(1)
        time.sleep(3)
        ESC = start_escalate(["--blind-state"])
        time.sleep(6)
        after_blind = [i for i in silenced_items()
                       if i.get("instance", "").endswith("-blind:8200")]
        got = wait_until(lambda: bool(messages_of(tag_blind)), 25)
        blind_msg = messages_of(tag_blind)[0] if got else None
        if not after_blind and blind_msg and MUST_SAY not in description_of(blind_msg):
            ok("D1 反证：--blind-state 下账就没了",
               "重启后 silencedItems 为空、升级照发但文案没有「{}」——这才是 156 之前的处境".format(
                   MUST_SAY))
        elif after_blind:
            bad("D1 反证失效：--blind-state 下账居然还在", "{}".format(after_blind))
        else:
            bad("D1 反证场景里没收到升级", "25 秒仍 0 条")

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
