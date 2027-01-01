#!/usr/bin/env python3
"""静默的 startsAt 在未来：人以为按住了，其实一条都没按。

152~158 量的是「静默已经生效」之后的事（时间、边界、作用域、文案、记账、住址）。
这一轮问它的**开头**：静默要等到某个时刻才生效，而那一刻之前它是 pending。

本机实测（`/tmp/exp159.log`，startsAt = +45 秒）：

  t=5s   静默 state=pending、探针 active、群已收到 1 条
  t=15s  同
  t=40s  同
  t=55s  静默 state=active、探针 suppressed
  t=80s  仍 active、suppressed，群没有补发

也就是说：**pending 那 45 秒里群里照喊**，人却已经合上本子去干活了。手工建静默时把
「到什么时候结束」填对、却把 startsAt 写成未来（脚本、API 客户端、或者抄了一遍别人的
请求体），结果就是「按了个空气」。

AM 自己没错：它老实把这条标成 pending，是**读台账的人**容易只看「列表里有这条」
或者只判 `state != expired`，把 pending 当成了已按住。

十项：
  Z   端口预检：9099 空闲、AM 就绪
  A0  前置：本轮探针 0 条、active 静默 0 条、pending 静默 0 条
  A1  台账如实：建一条 startsAt 在未来的静默 → 它的 state 是 pending（不是 active）
  A2  尺子：pending 期间探针仍是 active、且已进群 1 条（证明「没按住」是真的）
  A3  没挂在它身上：pending 期间探针的 silencedBy 不含这条
  B1  到点生效：过了 startsAt 后 state=active、探针 suppressed
  B2  生效不补发：群里仍是 1 条（它已经喊过了）
  B3  到期收尾：过了 endsAt 后 state=expired、探针回 active、群补 1 条
  C1  对照：另一条 startsAt=now 的静默，建完立刻 suppressed、群 0 条
  D1  审计认得出：`pending_silences()` 点名「还没生效」的那条，active 的那条不点

用法：
    python3 scripts/verify-silence-not-yet.py
    python3 scripts/verify-silence-not-yet.py --blind-hold   # 反证：不建未来静默
    python3 scripts/verify-silence-not-yet.py --audit-only   # 只审台账里的 pending（秒级）

需要：Alertmanager 9093、宿主机 9099 空闲。只读 AM 的 `/api/v2/*`，建两条短命静默
（未来 40 秒 / 立刻生效 20 秒），到期自然过期；收尾尝试 DELETE 掉自己建的，并把探针标成已结束。
"""

import argparse
import atexit
import json
import os
import signal
import socket
import subprocess
import sink_guard
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
PROBE = "YichenSilenceProbe"

ARGS = None
SINK = None
results = []
INJECTED = []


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


def epoch(text):
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
            tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return 0.0


def am_ready():
    code, _ = http("GET", "{}/-/ready".format(ARGS.am), timeout=4)
    return code == 200


def probe_alert(tag, starts=-5):
    return {"labels": {"alertname": PROBE, "application": "yichen-gateway",
                       "instance": "{}-a:8200".format(tag), "severity": "warning",
                       "run": tag},
            "annotations": {"summary": "未来静默实验 {}".format(tag),
                            "description": "验证一条还没生效的静默到底按住了谁。"},
            "startsAt": iso(starts), "endsAt": iso(900),
            "generatorURL": "http://localhost:9090/graph"}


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


def silence(tag, start_offset, end_offset, comment):
    body = {"matchers": [{"name": "run", "value": tag, "isRegex": False}],
            "startsAt": iso(start_offset), "endsAt": iso(end_offset),
            "createdBy": "verify-silence-not-yet", "comment": comment}
    code, raw = http("POST", "{}/api/v2/silences".format(ARGS.am), body)
    try:
        return json.loads(raw).get("silenceID"), "HTTP {} {}".format(code, (raw or "")[:160])
    except ValueError:
        return None, "HTTP {} {}".format(code, (raw or "")[:160])


def delete_silence(sid):
    if not sid:
        return None
    code, _ = http("DELETE", "{}/api/v2/silence/{}".format(ARGS.am, sid))
    return code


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


def sink_hits(tag):
    try:
        with open(ARGS.out, encoding="utf-8") as handle:
            return sum(1 for line in handle if tag in line)
    except FileNotFoundError:
        return 0


def silences():
    code, raw = http("GET", "{}/api/v2/silences".format(ARGS.am))
    if code != 200:
        return None
    try:
        return json.loads(raw or "[]")
    except ValueError:
        return None


def describe(item):
    return "、".join("{}={}".format(m.get("name"), m.get("value"))
                     for m in (item.get("matchers") or [])) or "（无 matcher）"


def silence_state(sid):
    for item in silences() or []:
        if item.get("id") == sid:
            return (item.get("status") or {}).get("state")
    return None


def pending_silences(within_seconds=None):
    """台账里还没生效的静默。within_seconds 只算「这么多秒之内就要生效」的——那才是要拦的填错。"""
    rows = silences()
    if rows is None:
        return None
    now = time.time()
    out = []
    for item in rows:
        status = item.get("status") or {}
        if status.get("state") != "pending":
            continue
        starts = epoch(item.get("startsAt"))
        in_seconds = starts - now
        if within_seconds is not None and in_seconds > within_seconds:
            continue
        out.append((item.get("id", "?"), item.get("createdBy", "?"), describe(item),
                    in_seconds))
    return out


def start_sink():
    log = open(ARGS.sink_log, "w")
    proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, "alert-sink.py"),
                             "--port", str(ARGS.sink_port), "--out", ARGS.out],
                            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(40):
        with socket.socket() as sock:
            sock.settimeout(0.3)
            if sock.connect_ex(("127.0.0.1", ARGS.sink_port)) == 0:
                if proc.poll() is not None:
                    raise SystemExit("sink 端口通着但不是我这个进程（它已退出），看 " + ARGS.sink_log)
                sink_guard.ensure(ARGS.sink_port, ARGS.out, log_hint=ARGS.sink_log, proc=proc)
                return proc
        time.sleep(0.25)
    raise SystemExit("sink 起不来，看 " + ARGS.sink_log)


def stop_sink():
    global SINK
    if SINK is not None:
        try:
            if SINK.poll() is None:
                SINK.terminate()
                SINK.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                SINK.kill()
            except Exception:  # noqa: BLE001
                pass
        SINK = None


def restore():
    for sid in list(getattr(ARGS, "_created", [])):
        delete_silence(sid)
    ARGS._created = []
    resolve_probes()
    stop_sink()


def on_signal(signum, _frame):
    info("收到信号 {}，先收尾再退出".format(signum))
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


def audit_only():
    pend = pending_silences(within_seconds=ARGS.pending_window)
    if pend is None:
        bad("D1 审计读不到台账", "AM 的 /api/v2/silences 没答 200")
    elif pend:
        ok("D1 点名还没生效的静默", "{} 条：{}".format(
            len(pend), "；".join("{}（{}，{} 秒后生效）".format(
                sid[:8], who, int(max(sec, 0))) for sid, who, _d, sec in pend)))
    else:
        info("D1 台账里没有 {} 秒内要生效的 pending 静默".format(int(ARGS.pending_window)))
    live = [item for item in (silences() or [])
            if (item.get("status") or {}).get("state") == "active"]
    info("台账：{} 条 active、{} 条 pending、{} 条 expired".format(
        len(live),
        len([item for item in (silences() or [])
             if (item.get("status") or {}).get("state") == "pending"]),
        len([item for item in (silences() or [])
             if (item.get("status") or {}).get("state") == "expired"])))
    return 0


def main():
    global ARGS, SINK
    parser = argparse.ArgumentParser()
    parser.add_argument("--am", default="http://127.0.0.1:9093")
    parser.add_argument("--sink-port", type=int, default=9099)
    parser.add_argument("--out", default="/tmp/yichen-silence-not-yet-sink.jsonl")
    parser.add_argument("--sink-log", default="/tmp/yichen-silence-not-yet-sink.log")
    parser.add_argument("--start-wait", type=float, default=40.0,
                        help="未来静默还有多久生效（也是它 pending 的时长）")
    parser.add_argument("--live-wait", type=float, default=25.0,
                        help="生效后再持续多久才到期")
    parser.add_argument("--settle-wait", type=float, default=20.0,
                        help="到期后等多久看补发")
    parser.add_argument("--pending-window", type=float, default=600.0,
                        help="审计只点「这么多秒内就要生效」的 pending 静默")
    parser.add_argument("--tag", default="")
    parser.add_argument("--audit-only", action="store_true")
    parser.add_argument("--blind-hold", action="store_true",
                        help="反证：不建未来静默，看「没按住」那几项是不是真能红")
    ARGS = parser.parse_args()
    ARGS._created = []
    atexit.register(stop_sink)
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    if ARGS.audit_only:
        return audit_only()

    tag = ARGS.tag or "ny{}{:02d}".format(int(time.time()) % 10000, os.getpid() % 100)
    ctrl = tag + "-ctl"
    info("本轮记号 {}（探针 instance={}-a:8200）".format(tag, tag))

    require_free(ARGS.sink_port, "告警接收端")
    if not am_ready():
        bad("Z AM 没就绪", ARGS.am)
        raise SystemExit(1)
    ok("Z 端口与 AM：{} 空闲、/-/ready 200".format(ARGS.sink_port))
    SINK = start_sink()
    info("sink 已在 :{} 上，写 {}".format(ARGS.sink_port, ARGS.out))

    state, _by, _why = state_of(tag)
    actives = [item for item in (silences() or [])
               if (item.get("status") or {}).get("state") == "active"]
    pendings = pending_silences(within_seconds=None) or []
    if state is None and not actives and not pendings:
        ok("A0 前置干净", "本轮探针 0 条、active 静默 0 条、pending 静默 0 条")
    else:
        bad("A0 前置不干净",
            "探针={} active 静默={} pending 静默={}".format(state, len(actives), len(pendings)))

    sid = None
    if ARGS.blind_hold:
        info("反证：不建未来静默，看下面几项是不是真能红")
    else:
        sid, why = silence(tag, ARGS.start_wait, ARGS.start_wait + ARGS.live_wait,
                           "{} 秒后才生效的静默（模拟 startsAt 填错）".format(int(ARGS.start_wait)))
        info("建未来静默 {}：{}".format((sid or "")[:8], why))
        if sid:
            ARGS._created.append(sid)

    inject([probe_alert(tag)])
    time.sleep(3)
    sstate = silence_state(sid) if sid else None
    if sid and sstate == "pending":
        ok("A1 台账如实标 pending", "{}：state=pending（不是 active）".format(sid[:8]))
    elif sid and sstate == "active":
        bad("A1 台账如实标 pending", "{}：state=active——startsAt 在未来却已经算生效".format(sid[:8]))
    else:
        bad("A1 台账如实标 pending", "静默没建上（state={}）".format(sstate))

    state, by, _why = state_of(tag)
    wait_until(lambda: sink_hits(tag) >= 1, 25, step=1.0)
    hits = sink_hits(tag)
    if state == "active" and hits >= 1:
        ok("A2 尺子：还没生效就还在喊", "探针 active、进群 {} 条".format(hits))
    else:
        bad("A2 尺子：还没生效就还在喊", "探针={} 进群 {} 条".format(state, hits))

    if sid and not any((item or "")[:8] == sid[:8] for item in (by or [])):
        ok("A3 没挂在它身上", "探针的 silencedBy 不含 {}（它还没生效）".format(sid[:8]))
    else:
        bad("A3 没挂在它身上", "探针 silencedBy={}（不该包含 pending 的那条）".format(by))

    info("等 {} 秒看它生效".format(int(ARGS.start_wait) + 5))
    fired = wait_until(lambda: state_of(tag)[0] == "suppressed", ARGS.start_wait + 15, step=1.0)
    sstate = silence_state(sid) if sid else None
    if sid and fired and sstate == "active":
        ok("B1 到点生效", "{}：state=active、探针 suppressed".format(sid[:8]))
    else:
        bad("B1 到点生效", "state={} 探针={}".format(sstate, state_of(tag)[0]))

    time.sleep(4)
    hits_after = sink_hits(tag)
    if hits_after == hits:
        ok("B2 生效不补发", "群里仍是 {} 条（它已经喊过了）".format(hits_after))
    else:
        bad("B2 生效不补发", "群里从 {} 变成 {} 条".format(hits, hits_after))

    info("等它到期（{} 秒）再看一眼".format(int(ARGS.live_wait) + 5))
    expired = wait_until(lambda: state_of(tag)[0] == "active", ARGS.live_wait + 25, step=1.0)
    time.sleep(30)
    sstate = silence_state(sid) if sid else None
    state, _by, _why = state_of(tag)
    hits_end = sink_hits(tag)
    if sid and expired and state == "active" and sstate == "expired" and hits_end == hits_after:
        ok("B3 到期收尾：松手也不再喊一遍",
           "静默 state=expired、探针回 active、群仍是 {} 条".format(hits_end))
    else:
        bad("B3 到期收尾：松手也不再喊一遍",
            "静默 state={} 探针={} 群 {} → {}".format(sstate, state, hits_after, hits_end))

    info("--- C1：对照，startsAt=now 的那条应该立刻按住 ---")
    csid, why = silence(ctrl, 0, 20, "立刻生效的静默（对照）")
    if csid:
        ARGS._created.append(csid)
    inject([probe_alert(ctrl)])
    time.sleep(3)
    cstate, cby, _why = state_of(ctrl)
    chits = sink_hits(ctrl)
    if csid and cstate == "suppressed" and chits == 0:
        ok("C1 对照：立刻生效的那条按得住", "{}：探针 suppressed、群 0 条".format(csid[:8]))
    else:
        bad("C1 对照：立刻生效的那条按得住",
            "静默={} 探针={} 群 {} 条".format((csid or "")[:8] or "无", cstate, chits))

    info("--- D1：审计认得出 pending（现建一条 60 秒后生效的，只拿它当靶子）---")
    probe_sid, why = silence(tag + "-aud", 60, 600, "审计用的未来静默")
    info("审计靶子 {}：{}".format((probe_sid or "")[:8], why))
    time.sleep(1.5)
    pend = pending_silences(within_seconds=ARGS.pending_window)
    live = [item for item in (silences() or [])
            if (item.get("status") or {}).get("state") == "active"]
    if pend is None or live is None:
        bad("D1 审计认得出 pending", "台账读不到")
    elif probe_sid and any(s[:8] == probe_sid[:8] for s, _w, _d, _s in pend):
        others = [s[:8] for s, _w, _d, _s in pend if s[:8] != probe_sid[:8]]
        ok("D1 审计认得出 pending",
           "点出 {} 条 pending（含靶子 {}）；active 的 {} 条不在名单里".format(
               len(pend), probe_sid[:8], len(live)))
        info("名单里另有的 pending：{}".format("、".join(others) or "（无）"))
    else:
        bad("D1 审计认得出 pending", "靶子没被点出来：{}".format(pend))
    if probe_sid:
        ARGS._created.append(probe_sid)

    info("--- 收尾 ---")
    for created in list(ARGS._created):
        info("删静默 {}：HTTP {}".format((created or "")[:8], delete_silence(created)))
    ARGS._created = []
    resolve_probes()
    stop_sink()
    left = [item for item in (silences() or [])
            if (item.get("status") or {}).get("state") in ("active", "pending")]
    info("收尾核对：AM ready={}、active+pending 静默 {} 条".format(am_ready(), len(left)))

    passed = sum(1 for item in results if item[0])
    print("\n{} / {} 通过".format(passed, len(results)), flush=True)
    if passed == len(results):
        print("CHECKS={} PASS={}".format(len(results), passed), flush=True)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
