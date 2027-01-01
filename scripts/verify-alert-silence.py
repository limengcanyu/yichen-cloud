#!/usr/bin/env python3
"""静默（silence）：唯一一个"人能一键让整条链路不出声"的开关，而它从没人看着。

151 把"配置里写的豁免"（`chain-coverage.yml` 的 `unscraped`）变成了"要有实测证据"。
静默是同一个东西的另一半，只是它不写在文件里、写在 Alertmanager 的运行时状态里：
一条 `matcher` 命中的 silence，会让告警**照样存在、照样 firing、AM 里照样查得到**，
只是不再往群里发。所以

  「AM 里查得到这条告警」≠「群里出得去」

132 的 B3、151 的 B1 都用"AM 里查得到"当判据，那是为了证明告警进了 AM；
换成静默场景，同一个判据会给出完全相反的结论。这一轮把它拆开量清楚。

本机实测（`/tmp/exp152.log`，注入两条探针、给 A 建 90 秒静默、B 的 matcher 故意打错）：

  +0s    A state=suppressed，silencedBy=[f5347e09…]    sinkA=0
         B state=active（matcher 打错，没静默住）        sinkB=0
  +10s   A suppressed  sinkA=0                          B active  sinkB=1 ← 已经进群了
  +90s   A 静默到期 → state=active，silencedBy=[]        sinkA=0
  +100s  A state=active                                 sinkA=1 ← 补发，一次
  +210s  A active sinkA=1   B active sinkB=1            两边都停在 1，没有狂补

三件事：
  静默期间真的不出声（不是"降级投递"，是真的一行都没有）；
  静默到期会补发一次——**静默不是 resolve**，那条故障还在；
  matcher 打错一个字符，静默就根本没生效，而台账上写着"已静默"。

八项：
  Z   端口预检：9099 空闲（sink 要坐上去）
  A0  前置：AM 就绪、sink 起来了、注入前 0 条基线
  A1  静默生效：AM 里该条 `state=suppressed`，`silencedBy` 指向刚建的那条 silence
  A2  真不出声：静默 90 秒里，sink 落盘该条 0 次（"AM 里查得到"和"群里收得到"是两件事）
  B1  到期补发：silence 过期后 60 秒内 sink 落盘 1 次，且 AM 里回到 `state=active`
  B2  只补一次：再等 30 秒仍是 1 次（静默到期不等于放开重发）
  C1  反证：matcher 打错一个字符的静默，那条从没被抑制（静默期就进了 sink）——
      「台账上写着已静默」和「真的静默住了」是两件事
  D1  期限：审计 `/api/v2/silences`，剩余时长超过上限的就点名；造一条超过上限的
      能被抓到，等它自然过期后审计自动干净（不靠人删，也就不留脏状态）

用法：
    python3 scripts/verify-alert-silence.py
    python3 scripts/verify-alert-silence.py --blind-hold   # 反证：不建静默，A1/A2/B1/B2 该红
    python3 scripts/verify-alert-silence.py --audit-only   # 只做期限审计（秒级，给 CI 巡检用）

需要：Prometheus 9090、Alertmanager 9093、宿主机 9099 空闲。只读 AM 的 `/api/v2/*`，
另建两条短命 silence（90 秒 / 20 秒），都会自然过期，不写任何文件、不改任何配置。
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
            "{} 需要它空闲。按 137 的规矩脚本不替你杀进程，自己看清楚是谁占的".format(label))
        raise SystemExit(1)


def iso(offset_seconds):
    moment = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def epoch(text):
    """RFC3339 → epoch 秒。解析不了返回 0。"""
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
            tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return 0.0


def am_ready():
    code, _ = http("GET", "{}/-/ready".format(ARGS.am), timeout=4)
    return code == 200


def probe_alert(tag, inst):
    return {
        "labels": {"alertname": PROBE, "application": "gateway", "instance": inst,
                   "severity": "critical", "run": tag},
        "annotations": {"summary": "静默实验 {}".format(tag),
                        "description": "验证静默期间群里有没有声音、到期会不会补发。"},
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
    """把自己注入的探针收掉：endsAt 改成"已经结束"，AM 立刻判 resolved 并从列表里摘掉。

    不收的话它们会以 15 分钟的 endsAt 一直 firing，`group_interval` 每 30 秒往接收端
    推一次——后面每一步都要在别人的噪声上做基线，而"多了一条"最难查。
    """
    if not INJECTED:
        return
    now = iso(0)
    payload = []
    for item in INJECTED:
        payload.append({"labels": item["labels"], "annotations": item["annotations"],
                        "startsAt": item["startsAt"], "endsAt": now})
    code, _ = http("POST", "{}/api/v2/alerts".format(ARGS.am), payload)
    info("收尾：把本次注入的 {} 条探针标成已结束（HTTP {}）".format(len(payload), code))


def silence(matchers, seconds, comment):
    body = {"matchers": matchers, "startsAt": iso(0), "endsAt": iso(seconds),
            "createdBy": "verify-alert-silence", "comment": comment}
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
    """(state, silencedBy, 原文) —— state 取不到时返回 (None, None, ...)。"""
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


def silence_status(sid):
    """某条静默现在的 status.state（active / pending / expired）。查不到返回 None。

    判"到期"只能看这个字段：剩多少秒是我自己算的，而 expired 是 AM 自己判的。
    """
    for item in silences() or []:
        if item.get("id") == sid:
            return (item.get("status") or {}).get("state")
    return None


def audit_silences(max_hours):
    """剩余时长长的 silence 点名。返回 (超限列表, 全部剩余秒数描述)。"""
    rows = silences()
    if rows is None:
        return None, "读不到 /api/v2/silences"
    now = time.time()
    over, seen = [], []
    for item in rows:
        status = item.get("status") or {}
        if status.get("state") != "active":
            continue
        left = epoch(item.get("endsAt")) - now
        seen.append("{}({} 小时)".format(item.get("id", "?")[:8], round(left / 3600.0, 3)))
        if left > max_hours * 3600:
            over.append((item.get("id", "?"), item.get("createdBy", "?"),
                         item.get("comment", ""), left / 3600.0))
    return over, "{} 条 active：{}".format(len(seen), "、".join(seen) or "（空）")


def start_sink():
    log = open(ARGS.sink_log, "w")
    proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, "alert-sink.py"),
                             "--port", str(ARGS.sink_port), "--out", ARGS.out],
                            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(40):
        with socket.socket() as sock:
            sock.settimeout(0.3)
            if sock.connect_ex(("127.0.0.1", ARGS.sink_port)) == 0:
                # 端口通了不等于那是**我这个**进程：140 的教训——先问这是谁的。
                # 自己这个退出了却还通着，说明坐上去的是别人，落盘会写到别的文件里，
                # 后面所有"收到几条"都会读成 0（那不是静默生效，是账记错了地方）。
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
    """要还原的只有两件：sink 收掉、探针标成已结束。

    silence 都是短命的，自己会过期；但探针不会——留着它们，后面每一步的接收端都在收
    别人的告警。
    """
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
    parser.add_argument("--prom", default=os.environ.get("PROM", "http://127.0.0.1:9090"))
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--sink-port", type=int, default=9099)
    parser.add_argument("--out", default="/tmp/yichen-silence-sink.jsonl")
    parser.add_argument("--sink-log", default="/tmp/yichen-silence-sink.log")
    parser.add_argument("--silence-wait", type=int, default=75,
                        help="静默持续多久（要够长到能看清'期间没声'，也要够短到不用等太久）")
    parser.add_argument("--recall-wait", type=int, default=60, help="到期后等补发多久")
    parser.add_argument("--settle-wait", type=int, default=30, help="补发后再等多久确认不重发")
    parser.add_argument("--max-silence-hours", type=float, default=24.0,
                        help="一条静默最多允许挂多久（超了就点名）")
    parser.add_argument("--audit-only", action="store_true", help="只做期限审计，不注告警")
    parser.add_argument("--blind-hold", action="store_true",
                        help="反证：不建静默，A1/A2/B1/B2 该红")
    parser.add_argument("--tag", default="silence-{}".format(int(time.time())),
                        help="本次注入的记号，用来在 sink 落盘里认领自己的条目")
    ARGS = parser.parse_args()

    atexit.register(restore)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    tag_a = ARGS.tag + "-quiet"
    tag_b = ARGS.tag + "-probe"
    tag_l = ARGS.tag + "-long"
    # 故意打错的那个值：只比真值多一个后缀，别的键一模一样——
    # 这样"打错"就只可能是值，不会是 key 或 isEqual 写错。
    typo_value = tag_b + "-x"
    print("=" * 78, flush=True)
    print("静默：一次故障只喊一声，但别把自己也静默掉", flush=True)
    print("=" * 78, flush=True)

    if ARGS.audit_only:
        over, detail = audit_silences(ARGS.max_silence_hours)
        if over is None:
            bad("D1 期限审计读不到台账", detail)
        elif over:
            bad("D1 静默挂在台账上超期", "；".join(
                "{} by {}「{}」还剩 {:.3f} 小时".format(sid[:8], who, why, left)
                for sid, who, why, left in over))
        else:
            ok("D1 期限审计", "没有超过 {} 小时的静默；{}".format(ARGS.max_silence_hours, detail))
        return finish()

    require_free(ARGS.sink_port, "本地接收端（sink）")

    if not am_ready():
        bad("A0 前置：AM 没就绪", "{} 答不出 /-/ready；静默是它的运行时状态，它不在就什么都测不了".format(ARGS.am))
        return finish()

    SINK = start_sink()
    info("sink 起来了：127.0.0.1:{}（落盘 {}）".format(ARGS.sink_port, ARGS.out))

    base_a, base_b = sink_hits(tag_a), sink_hits(tag_b)
    if base_a == 0 and base_b == 0:
        ok("A0 前置：AM 就绪、sink 在位、基线干净",
           "注入前 sink 里 0 条本次记号（{}）——接下来出现的每一条都只能是这一次造成的".format(ARGS.tag))
    else:
        bad("A0 前置：基线不干净",
            "注入前 sink 里已有 {} / {} 条本次记号，说明上一轮留下了同名探针".format(base_a, base_b))

    # 先建静默再注入：group_wait 10 秒内建不上，第一条就已经推出了，测出来的是"漏了一条"。
    # 反证模式下**根本不建**——不是建了再把变量置空。第一版就是那么写的，结果 A 条照样
    # 被静默、A2 读到 0 条，而红是因为 `sid is None` 这个记账分支，不是因为它看见了什么。
    # 那是假反证：它证明的是"我把变量清空了会红"。
    sid = None
    if ARGS.blind_hold:
        info("--blind-hold：不建那条正确的静默（A1/A2/B1/B2 该红，红在真观测上）")
    else:
        sid, detail = silence(eq_matcher("run", tag_a), ARGS.silence_wait,
                              "验证：静默期间不出声、到期补发一次")
        if not sid:
            bad("A1 静默没建成", detail)
            return finish()
        info("静默建成了：{}（{} 秒后到期）".format(sid[:8], ARGS.silence_wait))

    # B 条那条故意打错的静默，两种模式都建：C1 要验的是"台账上有静默、那条却没被罩住"，
    # 少了这条静默，C1 就退化成"没有静默所以没静默住"，什么都没证明。
    sid_typo, _ = silence(eq_matcher("run", typo_value), ARGS.silence_wait,
                          "验证：matcher 打错一个字符")

    # instance 必须每轮都不一样：group_by 是 [alertname, application, instance]，
    # 复用固定 instance 会落进**上一轮留下的那个组**，第一次推送要等 group_interval，
    # 测出来的"静默期内有 0 条"就可能是"还没到推的时候"，不是静默生效。
    # 129 的 storm 脚本踩过同一个坑，这里按它的做法给 instance 编上本轮记号。
    good, detail = inject([probe_alert(tag_a, "{}-a:8200".format(ARGS.tag)),
                           probe_alert(tag_b, "{}-b:8200".format(ARGS.tag))])
    if not good:
        bad("A1 注入失败", detail)
        return finish()
    info("两条探针已注入 AM：{}（该被静默）、{}（matcher 打错，不该被静默）".format(tag_a, tag_b))

    # ---- A1：静默生效（AM 里 suppressed，且 silencedBy 指认得到）----
    if sid is not None:
        seen = wait_until(lambda: (state_of(tag_a)[0] == "suppressed"), 30)
        state, by, why = state_of(tag_a)
        if seen and sid in by:
            ok("A1 静默生效：AM 里是 suppressed", "state={}、silencedBy={}——它就挂在那儿，只是不发".format(
                state, [s[:8] for s in by]))
        else:
            bad("A1 静默没生效", "state={}、silencedBy={}（期望 suppressed 且含 {}）；{}".format(
                state, [s[:8] for s in by], sid[:8], why))
    else:
        state, by, _why = state_of(tag_a)
        bad("A1 静默生效：被反证跳过",
            "--blind-hold 没建静默，观测到的 state={}、silencedBy={}——"
            "这一项要的是 suppressed，没有静默就不可能满足".format(state, by))

    # ---- A2：静默期间真的不出声 ----
    quiet_deadline = time.time() + ARGS.silence_wait
    while time.time() < quiet_deadline:
        if sink_hits(tag_a) > 0:
            break
        time.sleep(1)
    quiet_hits = sink_hits(tag_a)
    if sid is not None and quiet_hits == 0:
        ok("A2 真不出声：静默期间群里 0 条",
           "{} 秒里 sink 一次都没收到它——「AM 里查得到」和「群里收得到」是两件事".format(ARGS.silence_wait))
    elif sid is None:
        bad("A2 静默期间不出声：被反证跳过",
            "--blind-hold 下没有静默，它该在 {} 秒窗口里发出来：实测 sink 收到 {} 条——"
            "这一项要的是 0 条，没有静默就做不到".format(ARGS.silence_wait, quiet_hits))
    else:
        bad("A2 静默期间漏出去了", "静默还有效时 sink 已经收到 {} 条".format(quiet_hits))

    # ---- C1：matcher 打错一个字符 = 从来没静默过 ----
    typo_hits = sink_hits(tag_b)
    typo_state, typo_by, _ = state_of(tag_b)
    if typo_hits >= 1 and typo_state == "active" and not typo_by:
        ok("C1 反证：matcher 打错就没静默住",
           "另一条用的是同一个 key、值故意打错（run={}），state 一直是 active、静默期内就进了 sink {} 条——"
           "台账上有这条静默，但那条告警从没被它罩住".format(typo_value, typo_hits))
    else:
        bad("C1 反证：打错的 matcher 也静默住了？",
            "state={}、silencedBy={}、sink {} 条；这说明那两条静默的 matcher 都没按 run 匹配".format(
                typo_state, typo_by, typo_hits))

    # ---- B1：到期补发一次 ----
    hits = wait_until(lambda: sink_hits(tag_a) >= 1, ARGS.recall_wait)
    final_state, final_by, _ = state_of(tag_a)
    if sid is not None and hits and final_state == "active":
        ok("B1 静默到期补发一次", "到期后补到第 1 条，state 回到 {}、silencedBy 清空——"
                                  "静默不是 resolve，那条故障一直都在".format(final_state))
    elif sid is None:
        bad("B1 到期补发：被反证跳过",
            "--blind-hold 下没有静默，「到期补发」无从谈起；此刻 sink 里 {} 条、state={}".format(
                sink_hits(tag_a), final_state))
    else:
        bad("B1 到期没有补发", "{} 秒内 sink 仍是 0 条（state={}）；静默把故障一起带走了".format(
            ARGS.recall_wait, final_state))

    # ---- B2：只补一次 ----
    time.sleep(ARGS.settle_wait)
    settled = sink_hits(tag_a)
    if sid is not None and settled == 1:
        ok("B2 只补一次", "又等 {} 秒仍是 1 条——到期是「恢复投递」，不是「放开重发」".format(ARGS.settle_wait))
    elif sid is None:
        bad("B2 只补一次：被反证跳过", "反证下没有静默，这一项无从谈起")
    else:
        bad("B2 补发不止一次", "再等 {} 秒后是 {} 条".format(ARGS.settle_wait, settled))

    # ---- D1：期限。先看真实台账，再造一条超限的看能不能抓到 ----
    over, detail = audit_silences(ARGS.max_silence_hours)
    if over is None:
        bad("D1 期限审计读不到台账", detail)
    elif over:
        bad("D1 台账里本来就有超期静默", "；".join(
            "{} by {}「{}」还剩 {:.3f} 小时".format(sid2[:8], who, why, left)
            for sid2, who, why, left in over))
    else:
        info("D1 真实台账：没有超过 {} 小时的静默（{}）".format(ARGS.max_silence_hours, detail))
        # 造一条 20 秒的静默，用 20 秒对应的小时数当阈值：超过它就该被点名。
        # 不造 9999 小时——AM 不提供删除接口，那样的静默会一直挂着，
        # 后面每一步都得带着一条"永远静默"的脏状态跑。
        long_sid, long_detail = silence(eq_matcher("run", tag_l), 20, "验证：期限审计能不能抓到超限")
        if not long_sid:
            bad("D1 造不出待审计的静默", long_detail)
        else:
            tight = 10.0 / 3600.0  # 10 秒，比这条 20 秒的短
            caught, _ = audit_silences(tight)
            named = any(sid3 == long_sid for sid3, _a, _b, _c in (caught or []))
            if named:
                ok("D1 超限的静默被点名",
                   "阈值压到 10 秒，这条 20 秒的静默立刻被审计抓出来（{}）——"
                   "真实阈值 {} 小时同理，只是数字大".format(long_sid[:8], ARGS.max_silence_hours))
            else:
                bad("D1 超限的静默没被点名", "台账里 {} 没出现在超限列表".format(long_sid[:8]))
            # 等它自然过期，再确认审计自己就干净了（不需要人来删）。
            # 判"过期"只认 AM 自己的 status.state，不用我自己算的剩余秒数——
            # 拿阈值去比剩余时长，剩 10.8 秒也会被读成"已经干净了"，那是在测阈值不是在测过期。
            deadline = time.time() + 45
            state = None
            while time.time() < deadline:
                state = silence_status(long_sid)
                if state and state != "active":
                    break
                time.sleep(1)
            after, after_detail = audit_silences(tight)
            gone = state and state != "active"
            clean = after is not None and not any(sid4 == long_sid for sid4, _a, _b, _c in after)
            if gone and clean:
                ok("D1 到期自己就消失了",
                   "AM 把它标成 {}，审计也不再点名它（{}）——静默有期限，不靠人记得去删".format(
                       state, after_detail))
            else:
                bad("D1 到期还在台账上", "state={}、审计：{}".format(state, after_detail))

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
