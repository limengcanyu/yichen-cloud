#!/usr/bin/env python3
"""静默期里故障自己好了：那条恢复永远不来，到期也不补。

152 测清了一件事：静默期间不出声，到期会**补发一次 firing**——「静默不是 resolve」。
这一轮问的是它的另一面：如果故障在静默还没到期时自己好了，群里会收到什么？

本机实测（`/tmp/exp153.log`，注入 firing、建 75 秒静默、30 秒时把那条标成已结束）：

  +0s     state=suppressed，silencedBy 有值            sink=0
  +30s    仍是 suppressed                              sink=0
  +40s    标记 resolved 之后：AM 里 **absent**          sink=0
  +55s    absent                                       sink=0
  +78s    静默到期：absent                             sink=0
  +98s    到期后 40 秒仍是 0                            sink=0

对照组（`/tmp/exp153b.log`，同样的注入与自愈，**不建静默**）：

  +12s    firing 进群 1 条
  +10s    标 resolved 后：resolved 进群 1 条
  之后    各停在 1 条，没有重复

两张表放一起，答案是：

  一条被静默的故障，如果在静默期内自愈，群里**既没收到它出现，也永远收不到它恢复**；
  静默到期后也不补——因为 AM 里那条已经不在了，没有"未投递的恢复"这种东西可补。

这和 152 的"到期补 1 条 firing"不对称：firing 补得回来，是因为故障还在；
resolved 补不回来，是因为告警已经不在 AM 的列表里了。也就是说，静默能把一段故障
从群里的历史里整个抹掉，而群里那段时间看起来"一切正常"。

八项：
  Z   端口预检：9099 空闲（被占就红，不替你杀进程）
  A0  前置：AM 就绪、sink 在位、注入前 0 条基线
  A1  静默生效：该条 state=suppressed、silencedBy 指认得
  A2  静默期自愈不出声：标记已结束后，静默窗口里 firing 与 resolved **都没来**（0 条）
  A3  静默期内 AM 里就没了：那条从 /api/v2/alerts 消失（absent）——
      这就是"到期为什么补不回来"的原因：没有东西可补
  B1  到期也不补：静默到期后等 45 秒，sink 仍是 0 条（firing 不补、resolved 也不补）
  B2  不延迟补：再等 30 秒还是 0 条
  C1  对照组：另一条同样的注入与自愈、但不建静默 → firing 1 条 + resolved 1 条——
      证明群里那片空白是静默造成的，不是注入方式造成的
  D1  台账不留脏的：那条静默由 AM 自己标成 expired，本轮没有还挂着 active 的静默

用法：
    python3 scripts/verify-silence-swallows-recovery.py
    python3 scripts/verify-silence-swallows-recovery.py --blind-hold  # 反证：不建静默，A/B 该红
    python3 scripts/verify-silence-swallows-recovery.py --audit-only # 只读台账，不做注入

需要：Alertmanager 9093、宿主机 9099 空闲。只读 AM 的 `/api/v2/*`，建一条短命
silence（默认 60 秒，自己会过期），收尾把自己注入的探针标成已结束，不写任何配置。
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
        in_use = sock.connect_ex(("127.0.0.1", port)) == 0
    if in_use:
        bad("Z 端口 {} 被占用".format(port),
            "{} 需要它空闲。按 137 的规矩脚本不替你杀进程".format(label))
        raise SystemExit(1)


def iso(offset_seconds):
    moment = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def am_ready():
    code, _ = http("GET", "{}/-/ready".format(ARGS.am), timeout=4)
    return code == 200


def probe_alert(tag, inst, summary):
    return {
        "labels": {"alertname": PROBE, "application": "gateway", "instance": inst,
                   "severity": "critical", "run": tag},
        "annotations": {"summary": summary,
                        "description": "验证静默期间自愈时，那条恢复会不会来。"},
        "startsAt": iso(-5),
        "endsAt": iso(900),
        "generatorURL": "http://localhost:9090/graph",
    }


def inject(alerts):
    code, body = http("POST", "{}/api/v2/alerts".format(ARGS.am), alerts)
    if code in (200, 202):
        INJECTED.extend(alerts)
    return code in (200, 202), "HTTP {} {}".format(code, (body or "")[:120])


def heal(alert):
    """把一条探针标成"已经结束"：同 labels、同 startsAt，endsAt 改成现在。

    AM 收到它就当 resolved 处理（并从 firing 列表里摘掉）。这不是删除——
    它只是让这条告警自己好了，正是真实故障恢复的样子。
    """
    payload = {"labels": alert["labels"], "annotations": alert["annotations"],
               "startsAt": alert["startsAt"], "endsAt": iso(0)}
    code, body = http("POST", "{}/api/v2/alerts".format(ARGS.am), [payload])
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
    """收尾：把还挂着的探针标成已结束，后面每一步的接收端都不该再收我的噪声。"""
    if not INJECTED:
        return
    now = iso(0)
    payload = [{"labels": item["labels"], "annotations": item["annotations"],
                "startsAt": item["startsAt"], "endsAt": now} for item in INJECTED]
    code, _ = http("POST", "{}/api/v2/alerts".format(ARGS.am), payload)
    info("收尾：把本次注入的 {} 条探针标成已结束（HTTP {}）".format(len(payload), code))


def silence(matchers, seconds, comment):
    body = {"matchers": matchers, "startsAt": iso(0), "endsAt": iso(seconds),
            "createdBy": "verify-silence-swallows-recovery", "comment": comment}
    code, raw = http("POST", "{}/api/v2/silences".format(ARGS.am), body)
    try:
        sid = json.loads(raw).get("silenceID")
    except ValueError:
        sid = None
    if sid:
        SILENCES.append(sid)
    return sid, "HTTP {} {}".format(code, (raw or "")[:160])


def eq_matcher(name, value):
    return [{"name": name, "value": value, "isRegex": False, "isEqual": True}]


def state_of(tag):
    """(state, silencedBy, 原文)；告警不在 AM 里时返回 (None, None, "absent")。"""
    query = urllib.parse.quote('run="{}"'.format(tag))
    code, raw = http("GET", "{}/api/v2/alerts?filter={}".format(ARGS.am, query))
    if code != 200:
        return None, None, raw or "HTTP {}".format(code)
    try:
        arr = json.loads(raw or "[]")
    except ValueError:
        return None, None, (raw or "")[:200]
    if not arr:
        return None, None, "absent"
    status = arr[0].get("status") or {}
    return status.get("state"), status.get("silencedBy") or [], "ok"


def sink_kinds(tag):
    """sink 落盘里该记号出现过几次 firing、几次 resolved。

    只看组级 payload.status 不够：「恢复」时一条 payload 可能同时带 firing 与 resolved
    两个 alert。这里逐条 alert 数，才分得清"来了 1 条 firing"和"来了 firing+resolved"。
    """
    firing = resolved = 0
    try:
        with open(ARGS.out, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except FileNotFoundError:
        return 0, 0
    for line in lines:
        if tag not in line:
            continue
        try:
            payload = json.loads(line).get("payload") or {}
        except ValueError:
            continue
        for alert in payload.get("alerts") or []:
            labels = alert.get("labels") or {}
            if labels.get("run") != tag:
                continue
            if alert.get("status") == "resolved":
                resolved += 1
            else:
                firing += 1
    return firing, resolved


def silences():
    code, raw = http("GET", "{}/api/v2/silences".format(ARGS.am))
    if code != 200:
        return None
    try:
        return json.loads(raw or "[]")
    except ValueError:
        return None


def silence_status(sid):
    """判"到期"只认 AM 自己的 status.state，不用我自己算的剩余秒数。"""
    for item in silences() or []:
        if item.get("id") == sid:
            return (item.get("status") or {}).get("state")
    return None


def active_silences():
    rows = silences()
    if rows is None:
        return None
    return [item for item in rows if (item.get("status") or {}).get("state") == "active"]


def start_sink():
    log = open(ARGS.sink_log, "w")
    proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, "alert-sink.py"),
                             "--port", str(ARGS.sink_port), "--out", ARGS.out],
                            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(40):
        with socket.socket() as sock:
            sock.settimeout(0.3)
            if sock.connect_ex(("127.0.0.1", ARGS.sink_port)) == 0:
                # 端口通不等于那是**我这个**进程（152 的第三个坑）：自己退出了却还通着，
                # 说明坐上去的是别人，落盘会写到别的文件里，后面所有计数都会读成 0。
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


def wait_quiet(tag, seconds):
    """等 seconds 秒，但只要该记号在 sink 出现（firing 或 resolved）就提前返回实测值。"""
    deadline = time.time() + seconds
    while time.time() < deadline:
        firing, resolved = sink_kinds(tag)
        if firing or resolved:
            return firing, resolved
        time.sleep(1)
    return sink_kinds(tag)


def main():
    global ARGS, SINK

    parser = argparse.ArgumentParser()
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--sink-port", type=int, default=9099)
    parser.add_argument("--out", default="/tmp/yichen-silence-recovery-sink.jsonl")
    parser.add_argument("--sink-log", default="/tmp/yichen-silence-recovery-sink.log")
    parser.add_argument("--silence-wait", type=int, default=60,
                        help="静默持续多久：要够长到在期内自愈，也要够短到不用等太久")
    parser.add_argument("--heal-delay", type=int, default=12,
                        help="注入后多久让故障自己好了（要大于 group_wait，否则测的是没推而不是被静默）")
    parser.add_argument("--recall-wait", type=int, default=45, help="到期后等多久确认不补发")
    parser.add_argument("--settle-wait", type=int, default=30, help="再等多久确认不延迟补")
    parser.add_argument("--control-wait", type=int, default=60, help="对照组等 firing 与 resolved 各一条")
    parser.add_argument("--blind-hold", action="store_true",
                        help="反证：不建静默，A1/A2/A3/B1/B2 该红")
    parser.add_argument("--audit-only", action="store_true", help="只读台账，不注入、不起 sink")
    parser.add_argument("--tag", default="recovery-{}".format(int(time.time())))
    ARGS = parser.parse_args()

    atexit.register(restore)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    tag_a = ARGS.tag + "-healed"      # 被静默、又在静默期内自愈的那条
    tag_c = ARGS.tag + "-control"     # 对照组：同样自愈、不建静默

    print("=" * 78, flush=True)
    print("静默期里故障自己好了：那条恢复会不会来", flush=True)
    print("=" * 78, flush=True)

    if ARGS.audit_only:
        rows = active_silences()
        if rows is None:
            bad("Z 台账读不到", "{} 答不出 /api/v2/silences".format(ARGS.am))
        elif rows:
            bad("Z 台账上有活着的静默",
                "；".join("{} by {}「{}」".format(item.get("id", "?")[:8],
                                                 item.get("createdBy", "?"),
                                                 (item.get("comment") or "")[:40])
                         for item in rows))
        else:
            ok("Z 台账干净", "0 条 active 静默")
        return finish()

    require_free(ARGS.sink_port, "本地接收端（sink）")

    if not am_ready():
        bad("A0 前置：AM 没就绪", "{} 答不出 /-/ready".format(ARGS.am))
        return finish()

    SINK = start_sink()
    info("sink 起来了：127.0.0.1:{}（落盘 {}）".format(ARGS.sink_port, ARGS.out))

    base_a, base_c = sink_kinds(tag_a), sink_kinds(tag_c)
    if base_a == (0, 0) and base_c == (0, 0):
        ok("A0 前置：AM 就绪、sink 在位、基线干净",
           "注入前 sink 里 0 条本次记号（{}）——之后出现的每一条都只能是这一次造成的".format(ARGS.tag))
    else:
        bad("A0 前置：基线不干净",
            "注入前已有 {} / {} 条本次记号，说明上一轮留下了同名探针".format(base_a, base_c))

    # 先建静默再注入：group_wait 是 10 秒，静默建晚了第一条就已经推出去了，
    # 测出来的是"漏了一条"，不是"静默生效"。
    sid = None
    if ARGS.blind_hold:
        info("--blind-hold：不建静默（A1/A2/A3/B1/B2 该红，红在真观测上）")
    else:
        sid, detail = silence(eq_matcher("run", tag_a), ARGS.silence_wait,
                              "验证：静默期内自愈，恢复会不会来")
        if not sid:
            bad("A1 静默没建成", detail)
            return finish()
        info("静默建成了：{}（{} 秒后到期）".format(sid[:8], ARGS.silence_wait))

    # instance 每轮都要带记号：group_by 含 instance，复用固定值会落进上一轮那个组，
    # 首推要等 group_interval，测出来的"静默期内 0 条"就可能是"还没到推的时候"。
    alert_a = probe_alert(tag_a, "{}-healed:8200".format(ARGS.tag), "静默期内自愈 {} ".format(tag_a))
    good, detail = inject([alert_a])
    if not good:
        bad("A1 注入失败", detail)
        return finish()
    info("探针已注入 AM：{}（这条会被静默，然后在期内自己好了）".format(tag_a))

    # ---- A1：静默生效 ----
    if sid is not None:
        seen = wait_until(lambda: (state_of(tag_a)[0] == "suppressed"), 30)
        state, by, why = state_of(tag_a)
        if seen and sid in by:
            ok("A1 静默生效：AM 里是 suppressed",
               "state={}、silencedBy={}——挂着，但不发".format(state, [s[:8] for s in by]))
        else:
            bad("A1 静默没生效", "state={}、silencedBy={}（期望 suppressed 且含 {}）；{}".format(
                state, [s[:8] for s in by], sid[:8], why))
    else:
        state, by, _ = state_of(tag_a)
        bad("A1 静默生效：被反证跳过",
            "--blind-hold 没建静默，观测到 state={}、silencedBy={}——没有静默就不可能 suppressed".format(
                state, by))

    # ---- 让故障在静默期内自己好了 ----
    time.sleep(ARGS.heal_delay)
    healed, heal_detail = heal(alert_a)
    if not healed:
        bad("A2 前置：标记已结束失败", heal_detail)
        return finish()
    info("已把 {} 标成「已结束」（{}）——故障在静默还没到期时自己好了".format(tag_a, heal_detail))

    # ---- A2：静默窗口里 fired 与 resolved 都没来 ----
    left = max(5, ARGS.silence_wait - ARGS.heal_delay)
    firing, resolved = wait_quiet(tag_a, left)
    if sid is not None and firing == 0 and resolved == 0:
        ok("A2 静默期自愈不出声",
           "标记已结束后又在窗口里等了 {} 秒：firing 0 条、resolved 0 条——"
           "连恢复也没有，群里这段时间看起来什么都没有".format(left))
    elif sid is None:
        bad("A2 静默期自愈不出声：被反证跳过",
            "--blind-hold 下没有静默，它该在窗口里发出来：实测 firing {} 条、resolved {} 条——"
            "这一项要的是 0/0，没有静默就做不到".format(firing, resolved))
    else:
        bad("A2 静默期里漏出去了", "静默还有效时 sink 已收到 firing {} 条、resolved {} 条".format(
            firing, resolved))

    # ---- A3：AM 里那条已经不在（这就是"到期补不回来"的原因）----
    gone_state, gone_by, gone_why = state_of(tag_a)
    if sid is not None and gone_why == "absent":
        ok("A3 静默期内 AM 里就没了",
           "{} 从 /api/v2/alerts 消失了（absent）——所以到期也不可能有东西可补："
           "补发只补「还在 firing 的」，补不回一条已经不在的".format(tag_a))
    elif sid is None:
        bad("A3 AM 里已消失：被反证跳过",
            "反证下没有静默，此刻观测 state={}、{}".format(gone_state, gone_why))
    else:
        bad("A3 标记已结束后 AM 里还在", "state={}、silencedBy={}（{}）；这说明判「自愈」的方式没生效".format(
            gone_state, gone_by, gone_why))

    # ---- 等静默到期（只认 AM 自己的状态）----
    expired_state = None
    if sid is not None:
        deadline = time.time() + ARGS.silence_wait + 30
        while time.time() < deadline:
            expired_state = silence_status(sid)
            if expired_state and expired_state != "active":
                break
            time.sleep(1)
        info("静默到期：AM 标成 {}".format(expired_state))

    # ---- B1：到期也不补（firing 不补、resolved 也不补）----
    firing, resolved = wait_quiet(tag_a, ARGS.recall_wait)
    if sid is not None and firing == 0 and resolved == 0:
        ok("B1 到期也不补",
           "静默到期后又等了 {} 秒：仍是 firing 0 条、resolved 0 条——"
           "152 里到期补回的是「还 firing 的」，这一条已经自愈，补不回来".format(ARGS.recall_wait))
    elif sid is None:
        bad("B1 到期也不补：被反证跳过",
            "--blind-hold 下没有静默，到期后是 firing {} 条、resolved {} 条".format(firing, resolved))
    else:
        bad("B1 到期补发了", "到期后 sink 收到 firing {} 条、resolved {} 条（期望 0/0）——"
                            "那说明 AM 会补一条已经不在列表里的告警".format(firing, resolved))

    # ---- B2：不延迟补 ----
    time.sleep(ARGS.settle_wait)
    firing, resolved = sink_kinds(tag_a)
    if sid is not None and firing == 0 and resolved == 0:
        ok("B2 不延迟补", "再等 {} 秒还是 0/0——不是「慢半拍」，是根本不会补".format(ARGS.settle_wait))
    elif sid is None:
        bad("B2 不延迟补：被反证跳过", "反证下没有静默，这一项无从谈起")
    else:
        bad("B2 延迟补上了", "再等 {} 秒后是 firing {} 条、resolved {} 条".format(ARGS.settle_wait, firing, resolved))

    # ---- C1：对照组（同样的注入与自愈、不建静默）----
    # 这一项是上面所有"0 条"的尺子：没有它，A2/B1 的 0 条分不清是静默生效，
    # 还是我注入的方式本来就不会产生通知。
    alert_c = probe_alert(tag_c, "{}-control:8200".format(ARGS.tag), "对照组 {} ".format(tag_c))
    good, detail = inject([alert_c])
    if not good:
        bad("C1 对照组注入失败", detail)
        return finish()
    got_firing = wait_until(lambda: sink_kinds(tag_c)[0] >= 1, ARGS.control_wait)
    heal(alert_c)
    got_resolved = wait_until(lambda: sink_kinds(tag_c)[1] >= 1, ARGS.control_wait)
    c_firing, c_resolved = sink_kinds(tag_c)
    if got_firing and got_resolved:
        ok("C1 对照组：不静默就两条都到",
           "同样注入、同样自愈，没有静默时收到 firing {} 条、resolved {} 条——"
           "所以上面那片空白是静默造成的，不是注入方式造成的".format(c_firing, c_resolved))
    else:
        bad("C1 对照组没收到", "firing {} 条、resolved {} 条（期望各 ≥1）；"
                             "没有这条尺子，A2/B1 的 0 条说明不了任何事".format(c_firing, c_resolved))

    # ---- D1：静默自己过期，台账上不留脏的 ----
    # 判"干净"看两件：AM 自己把那条标成非 active（expired），且台账里没有本轮还活着的静默。
    # 反证下根本没建静默，那一项就是"没有残留"，也该绿——所以它不依赖 sid。
    mine = []
    for item in silences() or []:
        names = [m.get("name") for m in (item.get("matchers") or [])]
        values = [m.get("value") for m in (item.get("matchers") or [])]
        if "run" in names and tag_a in values:
            mine.append(item)
    still_active = [item.get("id", "?")[:8] for item in mine
                    if (item.get("status") or {}).get("state") == "active"]
    if still_active:
        bad("D1 台账上还挂着本轮的静默",
            "{} 仍是 active——它们本该自己过期".format("、".join(still_active)))
    elif sid is not None and expired_state and expired_state != "active":
        ok("D1 静默自己过期，不留脏台账",
           "AM 把 {} 标成 {}，台账里本轮 {} 条静默没有一条还在 active——"
           "静默有期限，自愈之后也不会留着一段「永远不出声」".format(
               sid[:8], expired_state, len(mine)))
    elif sid is not None:
        bad("D1 本轮静默状态读不出来", "sid={}、status={}".format(sid[:8], expired_state))
    else:
        ok("D1 台账上没有本轮的静默", "反证没建静默，台账自然干净（0 条 run={}）".format(tag_a))

    return finish()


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
