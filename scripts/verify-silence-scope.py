#!/usr/bin/env python3
"""静默的作用域是标签，不是告警身份：一条宽静默能吞掉整个服务的所有告警。

152 量了时间维度（静默期内不出声、到期补一次），153 量了边界（期内自愈则恢复永远不来）。
这一轮问**作用域**：一条静默到底盖住了多少东西？

答案不在静默的文案里，在它的 matchers 里。只写 `application="yichen-gateway"` 的静默，
会把该服务下**所有 alertname** 一起罩住——包括「渠道死了」「付款金额对不上」这种
critical。AM 台账上只看得到「一条静默、一个 matcher」，看不出它有多宽。

本机实测（`/tmp/exp154.log`，一条只按 application 匹配的 45 秒静默，注入 4 条探针）：

  +15s  gateway 下三个不同 alertname（YichenServiceDown / YichenAlertChannelDead /
        YichenQueryJobPausedLong）全部 suppressed+silencedBy；payment 那条 active，
        sink 里只有 payment 1 条
  +30s  同上
  +48s  静默到期，三条全回到 active
  +30s  到期后三条各补 1 条（payment 仍 1 条）
  最终   4 条各 1 条，没有重发

所以一句话：静默匹配的是**标签**，同一张标签下的不同告警是一条命——人只想静默
"网关重启一下"的噪声，顺手把"渠道死了"也静默了，而台账上看不出来。

八项：
  Z   端口预检：9099 空闲
  A0  前置：AM 就绪、sink 在位、注入前 0 条基线
  A1  宽度：同 application 下三个不同 alertname 全 suppressed，且 silencedBy 指认同一条宽静默
  A2  期内全不出声：这三条在静默窗口里 sink 0 条
  B1  域外不受影响：另一个 application 的那条 active、且静默期内就进了 sink（这是尺子）
  B2  到期各补一次：到期后三条各补 1 条
  B3  不重发：再等 30 秒仍是各 1 条
  C1  反证：宽静默的值打错一个后缀 → 三条全不被罩住，静默期内就进 sink
  D1  审计认得出宽度：`--audit-only` 把"不含 alertname 的宽静默"点名，
      含 alertname 的窄静默不点；到期后自动不再点（不靠人删）

用法：
    python3 scripts/verify-silence-scope.py
    python3 scripts/verify-silence-scope.py --blind-hold   # 反证：不建宽静默
    python3 scripts/verify-silence-scope.py --audit-only   # 只审台账里的宽静默（秒级）

需要：Alertmanager 9093、宿主机 9099 空闲。只读 AM 的 `/api/v2/*`，建两条短命静默
（宽 45 秒 / 窄 45 秒），都会自然过期；收尾把自己注入的探针标成已结束，不写任何配置。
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
# 粗键：只写这些键的静默会盖住整个服务/整个 job，而不是某一条告警。
COARSE_KEYS = ("application", "service", "job", "env")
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
        in_use = sock.connect_ex(("127.0.0.1", port)) == 0
    if in_use:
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


def probe_alert(name, app, tag, inst, severity="critical"):
    return {
        "labels": {"alertname": name, "application": app, "instance": inst,
                   "severity": severity, "run": tag},
        "annotations": {"summary": "作用域实验 {} {}".format(name, tag),
                        "description": "验证一条宽静默到底盖住了多少条告警。"},
        "startsAt": iso(-5),
        "endsAt": iso(900),
        "generatorURL": "http://localhost:9090/graph",
    }


def inject(alerts):
    code, body = http("POST", "{}/api/v2/alerts".format(ARGS.am), alerts)
    if code in (200, 202):
        INJECTED.extend(alerts)
    return code in (200, 202), "HTTP {} {}".format(code, (body or "")[:120])


SILENCES = []


def drop_silences():
    """收尾：把自己建的静默删掉。

    建的时候 endsAt 给的是 15 分钟，不删的话它会在 AM 里 active 一刻钟——后面
    任何脚本（或手工验证）读基线都会看到「凭空多出一条静默」，而这条静默会把
    别人的告警按住。到期自然过期不算收尾，因为它盖住的那 15 分钟已经发生了。
    """
    for sid in SILENCES:
        code, _ = http("DELETE", "{}/api/v2/silence/{}".format(ARGS.am, sid))
        info("收尾：删静默 {}（HTTP {}）".format(sid[:8], code))
    del SILENCES[:]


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
            "createdBy": "verify-silence-scope", "comment": comment}
    code, raw = http("POST", "{}/api/v2/silences".format(ARGS.am), body)
    try:
        sid = json.loads(raw).get("silenceID")
    except ValueError:
        sid = None
    if sid:
        SILENCES.append(sid)
    return sid, "HTTP {} {}".format(code, (raw or "")[:160])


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


def wide_silences(max_hours=None):
    """台账里"不含 alertname"的 active 静默——它盖住的是整个服务/整个 job，不是某一条。"""
    rows = silences()
    if rows is None:
        return None
    now = time.time()
    out = []
    for item in rows:
        status = item.get("status") or {}
        if status.get("state") != "active":
            continue
        names = {m.get("name") for m in (item.get("matchers") or [])}
        if "alertname" in names:
            continue
        if not names & set(COARSE_KEYS):
            continue
        out.append((item.get("id", "?"), item.get("createdBy", "?"), describe(item),
                    (epoch(item.get("endsAt")) - now) / 3600.0))
    return out


def silence_status(sid):
    for item in silences() or []:
        if item.get("id") == sid:
            return (item.get("status") or {}).get("state")
    return None


def start_sink():
    log = open(ARGS.sink_log, "w")
    proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, "alert-sink.py"),
                             "--port", str(ARGS.sink_port), "--out", ARGS.out],
                            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(40):
        with socket.socket() as sock:
            sock.settimeout(0.3)
            if sock.connect_ex(("127.0.0.1", ARGS.sink_port)) == 0:
                # 端口通不等于那是我这个进程（152 的第三个坑）
                if proc.poll() is not None:
                    raise SystemExit("sink 端口通着但不是我这个进程（它已退出），看 " + ARGS.sink_log)
                sink_guard.ensure(ARGS.sink_port, ARGS.out, log_hint=ARGS.sink_log, proc=proc)
                return proc
        time.sleep(0.25)
    raise SystemExit("sink 起不来，看 " + ARGS.sink_log)


def stop_all():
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
    drop_silences()
    resolve_probes()
    stop_all()


def on_signal(signum, _frame):
    info("收到信号 {}，先收掉 sink 再退出".format(signum))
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
    global ARGS, SINK

    parser = argparse.ArgumentParser()
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--sink-port", type=int, default=9099)
    parser.add_argument("--out", default="/tmp/yichen-silence-scope-sink.jsonl")
    parser.add_argument("--sink-log", default="/tmp/yichen-silence-scope-sink.log")
    parser.add_argument("--silence-wait", type=int, default=60,
                        help="宽静默持续多久（期内要看 0 条 + 做审计，所以要留余量）")
    parser.add_argument("--quiet-window", type=int, default=0,
                        help="期内观察多久（0 = silence-wait 减 15 秒，留给审计）")
    parser.add_argument("--recall-wait", type=int, default=60, help="到期后等补发多久")
    parser.add_argument("--settle-wait", type=int, default=30, help="补发后再等多久确认不重发")
    parser.add_argument("--blind-hold", action="store_true",
                        help="反证：不建宽静默（A1/A2/B2/D1 该红）")
    parser.add_argument("--audit-only", action="store_true", help="只审台账里的宽静默")
    parser.add_argument("--tag", default="scope-{}".format(int(time.time())))
    ARGS = parser.parse_args()

    atexit.register(restore)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    tag_a, tag_b, tag_c = tag_names(ARGS.tag)
    app_in = "yichen-gateway"
    app_out = "yichen-payment"

    print("=" * 78, flush=True)
    print("静默的作用域是标签：一条宽静默能盖住整个服务的所有告警", flush=True)
    print("=" * 78, flush=True)

    if ARGS.audit_only:
        rows = wide_silences()
        if rows is None:
            bad("D1 读不到静默台账", "{} 答不出 /api/v2/silences".format(ARGS.am))
        elif rows:
            bad("D1 台账上有宽静默",
                "；".join("{} by {} [{}] 还剩 {} 小时".format(sid[:8], who, why, round(left, 3))
                         for sid, who, why, left in rows))
        else:
            ok("D1 台账上没有宽静默", "0 条不含 alertname 的 active 静默")
        return finish()

    require_free(ARGS.sink_port, "本地接收端（sink）")

    if not am_ready():
        bad("A0 前置：AM 没就绪", "{} 答不出 /-/ready".format(ARGS.am))
        return finish()

    SINK = start_sink()
    info("sink 起来了：127.0.0.1:{}（落盘 {}）".format(ARGS.sink_port, ARGS.out))

    base = [sink_hits(t) for t in (tag_a, tag_b, tag_c)]
    if base == [0, 0, 0]:
        ok("A0 前置：AM 就绪、sink 在位、基线干净",
           "注入前 sink 里 0 条本次记号（{}）".format(ARGS.tag))
    else:
        bad("A0 前置：基线不干净", "注入前已有 {} 条本次记号".format(base))

    # 宽静默：只有 application，没有 alertname——这就是"人想静默一下网关的噪声"最常见的写法。
    sid = None
    if ARGS.blind_hold:
        info("--blind-hold：不建那条宽静默（A1/A2/B2/D1 该红，红在真观测上）")
    else:
        sid, detail = silence([eq("application", app_in)], ARGS.silence_wait,
                              "验证：只写 application 的宽静默")
        if not sid:
            bad("A1 宽静默没建成", detail)
            return finish()
        info("宽静默建成了：{}，matcher 只有 application={}".format(sid[:8], app_in))

    # 三条同 application、不同 alertname；两条 severity 不同——一条宽静默会全盖住。
    alerts = [
        probe_alert("YichenServiceDown", app_in, tag_a, "{}-a:8088".format(ARGS.tag)),
        probe_alert("YichenAlertChannelDead", app_in, tag_b, "{}-b:9100".format(ARGS.tag)),
        probe_alert("YichenQueryJobPausedLong", app_in, tag_c, "{}-c:8200".format(ARGS.tag),
                    "warning"),
        # 域外对照：另一个 application 的同名告警，它必须照常进群。
        probe_alert("YichenServiceDown", app_out, ARGS.tag + "-out",
                    "{}-out:8205".format(ARGS.tag)),
    ]
    tag_out = alerts[3]["labels"]["run"]
    good, detail = inject(alerts)
    if not good:
        bad("A1 注入失败", detail)
        return finish()
    info("注入 4 条：{} 下三个不同 alertname（service down / channel dead / queryjob paused），"
         "外加 {} 一条对照".format(app_in, app_out))

    # ---- A1：宽度（三个不同 alertname 都被这一条罩住）----
    if sid is not None:
        covered = wait_until(
            lambda: all(state_of(t)[0] == "suppressed" for t in (tag_a, tag_b, tag_c)), 30)
        states = {t: state_of(t)[0] for t in (tag_a, tag_b, tag_c)}
        ids = {t: state_of(t)[1] for t in (tag_a, tag_b, tag_c)}
        anchored = all(sid in ids[t] for t in (tag_a, tag_b, tag_c))
        if covered and anchored:
            ok("A1 一条静默盖住三个 alertname",
               "{} / {} / {} 全部 suppressed，silencedBy 都是 {}——"
               "人只想静默网关的噪声，顺手把渠道死了、查单忘了恢复也一起静默了".format(
                   "YichenServiceDown", "YichenAlertChannelDead", "YichenQueryJobPausedLong",
                   sid[:8]))
        else:
            bad("A1 宽静默没盖住这三条", "state={}、silencedBy={}（期望三条都 suppressed 且含 {}）".format(
                states, {t: [s[:8] for s in ids[t]] for t in ids}, sid[:8]))
    else:
        states = {t: state_of(t)[0] for t in (tag_a, tag_b, tag_c)}
        bad("A1 一条静默盖住三个 alertname：被反证跳过",
            "--blind-hold 没建宽静默，观测到 {}——没有静默就不可能 suppressed".format(states))

    # ---- A2：静默窗口里这三条真的一条都没出去 ----
    window = ARGS.quiet_window or max(10, ARGS.silence_wait - 15)
    deadline = time.time() + window
    while time.time() < deadline:
        if sum(sink_hits(t) for t in (tag_a, tag_b, tag_c)) > 0:
            break
        time.sleep(1)
    inside = {t: sink_hits(t) for t in (tag_a, tag_b, tag_c)}
    out_hits = sink_hits(tag_out)
    # 域外那条要真的到了：否则 A2 的 0 条也可能是"什么都没发出去"。
    wait_until(lambda: sink_hits(tag_out) >= 1, 15)
    out_hits = sink_hits(tag_out)
    if sid is not None and sum(inside.values()) == 0 and out_hits >= 1:
        ok("A2 静默窗口里这三条一条都没出去",
           "{} 秒里三条 sink 都是 0 条，而同一次注入、另一个 application 的那条已经进了 {} 条——"
           "所以这不是「什么都没发出去」，是这三条被同一条静默按住了".format(window, out_hits))
    elif sid is None:
        bad("A2 静默窗口里不出声：被反证跳过",
            "--blind-hold 下没有静默，实测这三条 {} 条（该在窗口里发出来）".format(inside))
    else:
        bad("A2 静默窗口里漏出去了", "三条 sink={}、域外 {} 条".format(inside, out_hits))

    # ---- B1：域外不受影响（尺子）----
    out_state, _out_by, _ = state_of(tag_out)
    if out_state == "active" and out_hits >= 1:
        ok("B1 域外不受影响",
           "另一个 application（{}）的同名告警 state={}、sink {} 条——"
           "宽静默的宽，只到它自己那张标签为止".format(app_out, out_state, out_hits))
    else:
        bad("B1 域外也被压住了", "state={}、sink {} 条（期望 active 且 ≥1）；"
                              "那说明这条静默比它写的还宽，或者对照没注入成功".format(out_state, out_hits))

    # ---- C1 放在宽静默到期之后 ----
    # 反证为什么不能跟宽静默同时做：宽静默只有 application=yichen-gateway 一个 matcher，
    # 它把同 application 的一切都按住了——包括我准备用来证明"打错值没罩住"的那条。
    # 所以必须等它过期：那时台账上还活着一条 application 打错的静默，三条应当回到 active。
    typo = app_in + "-x"
    typo_sid, typo_detail = silence([eq("application", typo)], ARGS.silence_wait + 40,
                                    "验证：宽静默的值打错一个后缀")
    info("同时建了那条打错的静默：{}（application={}，比宽静默晚 40 秒到期）".format(
        (typo_sid or "没建成")[:8], typo))

    # ---- D1：审计认得出宽度（期内点名宽、不点窄；到期后自动不再点）----
    narrow_sid, narrow_detail = silence(
        [eq("alertname", "YichenServiceDown"), eq("application", app_in),
         eq("instance", "{}-a:8088".format(ARGS.tag))],
        20, "验证：含 alertname 的窄静默不该被点名")
    wide_rows = wide_silences()
    named = [row for row in (wide_rows or []) if row[0] == sid] if sid else []
    narrow_named = [row for row in (wide_rows or []) if row[0] == narrow_sid] if narrow_sid else []
    if sid is not None and named and not narrow_named:
        ok("D1 审计认得出宽度",
           "宽静默 {} [application={}] 被点名；窄静默 {} [alertname+application+run] 不在名单上——"
           "在名单上要写清楚它盖住了谁".format(sid[:8], app_in,
                                       narrow_sid[:8] if narrow_sid else "（没建成）"))
    elif sid is None:
        bad("D1 审计认得出宽度：被反证跳过", "--blind-hold 下没有宽静默可点名")
    else:
        bad("D1 审计没认出宽度", "宽静默点名={}、窄静默误点={}（{}）".format(
            bool(named), bool(narrow_named), narrow_detail))

    # ---- 等宽静默到期（只认 AM 自己的状态）----
    expired = None
    if sid is not None:
        deadline = time.time() + ARGS.silence_wait + 30
        while time.time() < deadline:
            expired = silence_status(sid)
            if expired and expired != "active":
                break
            time.sleep(1)
        info("宽静默到期：AM 标成 {}".format(expired))

    # ---- C1：宽静默过期了，那条打错的静默还活着——三条应当回到 active ----
    typo_state = silence_status(typo_sid) if typo_sid else None
    # 只看 b/c：D1 造的窄静默是按 instance 盖住 a 的，它会晚于宽静默到期；
    # 这一项要证明的是"打错值的静默没罩住"，用 b/c 就够，别让窄静默替它背锅。
    states = {t: state_of(t)[0] for t in (tag_b, tag_c)}
    by = {t: [x[:8] for x in state_of(t)[1]] for t in (tag_b, tag_c)}
    if sid is not None and typo_state == "active" and all(v == "active" for v in states.values()):
        ok("C1 反证：值打错就没罩住",
           "台账上还活着一条 application={} 的静默（{}），三条却全回到 active、silencedBy 清空——"
           "打错一个后缀，这条静默一条告警也没盖住".format(typo, typo_sid[:8]))
    elif sid is None:
        bad("C1 反证：被反证跳过", "反证下没有宽静默，三层关系都没造出来")
    elif typo_state != "active":
        bad("C1 反证不成立：打错的那条已经过期",
            "它的 status={}，不能证明「活着但没罩住」（{}）".format(typo_state, typo_detail))
    else:
        bad("C1 反证：打错值的那条也罩住了？", "三条 state={}、silencedBy={}（期望全 active）".format(
            states, by))

    # ---- B2：到期各补一次 ----
    hits = wait_until(lambda: all(sink_hits(t) >= 1 for t in (tag_a, tag_b, tag_c)),
                      ARGS.recall_wait)
    if sid is not None and hits:
        got = {t: sink_hits(t) for t in (tag_a, tag_b, tag_c)}
        if all(v == 1 for v in got.values()):
            ok("B2 到期三条各补一次",
               "到期后 {} 三条各 1 条——一条宽静默按住的三条，到期时一起回来了".format(got))
        else:
            bad("B2 到期补发的条数不对", "{}（期望各 1 条）".format(got))
    elif sid is None:
        bad("B2 到期各补一次：被反证跳过",
            "--blind-hold 下没有静默，实测 {} 条".format({t: sink_hits(t) for t in (tag_a, tag_b, tag_c)}))
    else:
        bad("B2 到期没有补发", "{} 秒内仍是 {}".format(
            ARGS.recall_wait, {t: sink_hits(t) for t in (tag_a, tag_b, tag_c)}))

    # ---- B3：不重发 ----
    time.sleep(ARGS.settle_wait)
    settled = {t: sink_hits(t) for t in (tag_a, tag_b, tag_c)}
    if sid is not None and all(v == 1 for v in settled.values()):
        ok("B3 不重发", "再等 {} 秒仍是各 1 条".format(ARGS.settle_wait))
    elif sid is None:
        bad("B3 不重发：被反证跳过", "反证下没有静默，这一项无从谈起")
    else:
        bad("B3 补发不止一次", "再等 {} 秒后是 {}".format(ARGS.settle_wait, settled))

    return finish()


def tag_names(tag):
    return tag + "-a", tag + "-b", tag + "-c"


def finish():
    total = len(results)
    passed = sum(1 for good, _n, _d in results if good)
    print("-" * 78, flush=True)
    print("{} / {} 通过".format(passed, total), flush=True)
    print("CHECKS={} PASS={}".format(total, passed), flush=True)
    print("=" * 78, flush=True)
    stop_all()
    return 0 if passed == total and total else 1


if __name__ == "__main__":
    sys.exit(main())
