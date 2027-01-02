#!/usr/bin/env python3
"""监控自己瞎了，谁去按警铃——而"收到心跳"并不等于"上游还活着"。

第一百三十轮证明了 Prometheus 一停，群里一个字都没有（静默比误报更糟）。
这一轮补的是"那谁来喊"，结果两个候选方案都被实测打了一顿：

**假解一：抓自己。** 给 Prometheus 加一个 `job_name: prometheus` 的 target，
规则 `up{job="prometheus"} == 0` 就能报"抓不到自己"。听起来闭环了，
但规则是 Prometheus 自己评估的——进程一停，这条规则就没人跑。
D3 实测：暂停期间 AM 里根本不会出现 `YichenPrometheusSelfDown`。自抓自评是循环依赖。

**假解二：心跳。** 一条永远 firing 的 `YichenWatchdog`，单独路由到宿主机 :9101，
`repeat_interval` 压到 1 分钟，外部"超过 N 分钟没心跳"就算链路断了。
这确实是标准做法，但**光数心跳会被骗**：AM 手里有这条告警，Prometheus 停了它照样按
`repeat_interval` 拿缓存重推。D1 实测：暂停 105 秒，心跳 14:38:01、14:39:01 一条不少。

**真解：心跳里得带一个会走的数字。** 规则写成 `timestamp(vector(1))`，注解里
`{{ $value }}` 就是这次评估的时刻。AM 重推的是缓存内容，这个数字**冻住不动**——
D2 实测：三条心跳的注解时刻都停在同一点，落后 146.1 秒。

所以这一轮真正验的不是"有没有心跳"，是"心跳里的时刻还走不走"。

十二项：
  A1 配置层：`prometheus.yml` 有自抓的 job，target 指向 9090
  A2 规则层：两条规则都在，心跳的 expr 是 `timestamp(vector(1))`、注解带 `$value`
  B1 运行态：`up{job="prometheus"} == 1`（自抓真的通了，不是配置写了没生效）
  B2 运行态：AM 里有一条**不带 instance** 的心跳（带 instance 的是别人的探针，不算）
  C0 路由层：往 AM 塞两条同名告警（一条带 instance、一条不带），前者必须 0 条到达
  C1 心跳节拍：≥3 条、每个间隔在 [8, 60] 秒、至少两个不同的评估时刻
  C2 心跳新鲜：等到过一条 ≤ 40 秒的（AM 会重推缓存，手上这批可能都是旧的，那不是故障）。
              秒级阈值都建立在"两机同步"上，所以先量钟差（Prometheus 的 `time()`）：容差内
              按 `lag - skew` 判，容差外（> 5 秒）直接拒判——偏 60 秒的钟差面前 40 秒没有意义
  C3 群里不刷屏：本地接收端（:9099）收到的心跳条数 = 0
  D1 暂停期间**仍有**心跳到达（≥1 条）—— 收到心跳 ≠ 上游活着
  D2 暂停期间心跳的"当前时间 − 注解时刻" > 60 秒 —— 只有这个数字能揭穿
  D3 暂停期间 AM 里没有 `YichenPrometheusSelfDown` —— 自抓自评救不了自己
  E1 恢复后 100 秒内，心跳的时刻重新走起来（有一条 ≤ 40 秒）

用法：
    python3 scripts/verify-alert-watchdog.py --yes

反证开关：`--inject-skew N`（假装 Prometheus 快 N 秒）、`--inject-cadence N` /
`--inject-stale S`（假心跳）、`--inject-presence` / `--blind-presence`（D3 探针）、
`--blind-identity`（退回只按 alertname 认领）。

需要：Prometheus 9090、Alertmanager 9093、宿主机 9099 与 9101 空闲、
`yichen-cloud-prometheus-1` 容器在跑。会 pause / unpause 它，`finally` 兜底。
只改内存态，不写任何配置文件。
"""

import argparse
import datetime
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

import sink_guard

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
PROM_YML = os.path.join(ROOT, "deploy", "prometheus", "prometheus.yml")
RULES_YML = os.path.join(ROOT, "deploy", "prometheus", "rules.yml")

WATCHDOG = "YichenWatchdog"
SELF_DOWN = "YichenPrometheusSelfDown"

# 心跳注解里的"评估时刻"最多允许落后这么多秒。
# 别按"评估 15 秒"来定这个数：AM 重推的是它上一次 flush 时那份内容，正常状态下实测
# 就会落后 47~53 秒（一个 repeat 周期）。这正好说明"只看有没有心跳"毫无意义——
# 常态下心跳的内容就差了一个周期（132 把 repeat 压到 15s 后实测 26~67 秒），但它还在按点到达。
# 90 = 最坏滞后之上再留 20 余秒，只用来判“新鲜”，不承担断链判定（那是 132 的 watchdog-guard）。
# C1 的节拍窗口：下限挡"一次 flush 里连发"（AM 的 group_interval 是 5s），
# 上限挡"断了很久再补一票"（repeat_interval 15s，60 秒已是四倍余量）。
CADENCE_MIN = 8.0
CADENCE_MAX = 60.0

# 新鲜度分两层：FRESH_MAX 是"没有一条是陈的"，FRESH_TIGHT 是"真的有一条是刚评估的"。
# 只有 FRESH_MAX 时，三条全 85 秒也算新鲜——那不是新鲜，只是没到 90。
FRESH_MAX = 90.0
FRESH_TIGHT = 40.0
# 两台机器的钟差容差。上面的秒级阈值都建立在"两机同步"这个没写出来的前提上：
# lag = receivedAt(本机 sink) - 注解时刻(Prometheus)。差 30 秒，≤40 实际就是 ≤10。
# 容差内的偏置由 lag_of() 减掉，容差外直接拒判（见 C2）。
CLOCK_SLACK = 5.0
# 暂停期间允许的落后下限：低于这个就说明"冻住"没被测出来
STALE_MIN = 60.0

ARGS = None
SKEW = 0.0          # Prometheus 那台比本机快多少秒（main 里量，--inject-skew 可覆盖）
SKEW_REAL = 0.0     # 实测值，不被任何反证开关改：D2 这类物理量必须用真实的钟差
SKEW_RTT = 0.0
SKEW_ERR = ""
results = []
PROCS = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def info(text):
    print("[INFO] {}".format(text))


def http(method, url, body=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, socket.timeout, OSError) as exc:
        return None, str(exc)


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True)


def port_busy(port):
    with socket.socket() as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _port_busy(port):
    with socket.socket() as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def require_free(port, label=""):
    """起进程前：端口被占就红，绝不 kill。理由见 docs/design/port-guard.md。

    以前这里是 `lsof … | xargs kill -9`：本机跑这个脚本时会把真开着的
    适配器 / 落盘接收端 / guard 一起打掉，日志里一个字都不提杀了谁。
    """
    if _port_busy(port):
        raise SystemExit(
            "端口 {}（{}）被占用，先看是谁再决定：\n"
            "  lsof -nP -iTCP:{} -sTCP:LISTEN\n"
            "确认那是上一轮的残留再 kill；本脚本不会替你杀进程。".format(
                port, label or "验证进程", port))


def wait_port_released(port, timeout=6.0):
    """收拾完自己起的进程后等端口释放，超时只提示不红——杀只限于 PROCS。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _port_busy(port):
            return True
        time.sleep(0.3)
    print("[INFO] 端口 {} 过了 {} 秒还没释放（自己起的进程已 kill，"
          "可能是别人的进程或 TIME_WAIT）".format(port, int(timeout)))
    return False


def prom_query(expr):
    q = urllib.parse.urlencode({"query": expr})
    code, body = http("GET", "{}/api/v1/query?{}".format(ARGS.prom, q))
    if code != 200:
        return None, body
    try:
        return json.loads(body)["data"]["result"], ""
    except (KeyError, ValueError) as exc:
        return None, "解析失败: {}".format(exc)


def prom_skew():
    """量两台机器差几秒：Prometheus 的 time() 减本机往返中点。

    `time()` 返回 **scalar**，`data.result` 是 [时间戳, "值"]，不是 [{metric, value}]——
    照 vector 的写法取 result[0]["value"] 会拿到一个 float，再报
    'float' object is not subscriptable（本轮踩过）。
    """
    t0 = time.time()
    res, err = prom_query("time()")
    t1 = time.time()
    if not res:
        return 0.0, 0.0, err or "Prometheus 没返回 time()"
    try:
        prom = float(res[1])
    except (IndexError, TypeError, ValueError):
        return 0.0, 0.0, "time() 的返回不是 [时间戳, 值]：{!r}".format(res)[:120]
    return prom - (t0 + t1) / 2, t1 - t0, ""


def lag_of(r, s):
    """本机收到时刻 - 注解里的评估时刻 - 两机钟差。

    r 由本地 sink 打、s 由 Prometheus 打，相减之前必须先把钟差减掉，否则阈值自带偏置。
    """
    return r - s - SKEW


def am_alerts(alertname):
    q = urllib.parse.urlencode({"filter": 'alertname="{}"'.format(alertname)})
    code, body = http("GET", "{}/api/v2/alerts?{}".format(ARGS.am, q))
    if code != 200:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def start_sink(port, out, log):
    require_free(port, "落盘接收端")
    proc = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "alert-sink.py"),
         "--port", str(port), "--out", out],
        stdout=open(log, "w"), stderr=subprocess.STDOUT)
    PROCS.append(proc)
    for _ in range(40):
        if port_busy(port):
            return proc
        time.sleep(0.25)
    return proc


def stop_sinks():
    for proc in PROCS:
        try:
            proc.send_signal(signal.SIGKILL)
        except OSError:
            pass
    PROCS.clear()
    if ARGS is not None:
        wait_port_released(ARGS.beat_port)
        wait_port_released(ARGS.sink_port)


def paused(container):
    out = sh("docker inspect -f '{{.State.Paused}}' " + container)
    return out.stdout.strip() == "true"


def set_pause(container, on):
    verb = "pause" if on else "unpause"
    out = sh("docker {} {}".format(verb, container))
    if out.returncode != 0:
        info("docker {} 失败（可能已处于该状态）：{}".format(verb, out.stderr.strip()[:90]))


BEAT_NUM = re.compile(r"(-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)")

# 心跳的身份：alertname 只说明"哪条规则"，instance 才说明"谁评估的"。
# 心跳的 expr 是 `timestamp(vector(1))`——`vector(1)` 没有任何标签，所以**真心跳没有
# instance**（AM 里那条的 labels 只有 alertname/severity/bot/application）。
# 135 的反证探针用真名 YichenWatchdog + instance escalation-probe-f1-*:9999，
# 路由只看 alertname，它照样被推进 :9101；只按 alertname 认领就会把它当自己的心跳。
EXPECT_NO_INSTANCE = True  # 真心跳不带 instance；带 instance 的同名告警是别人的
SINCE = None               # 落盘清空之后的时刻：只认这之后收到的记录


def heartbeats(out, alertname=WATCHDOG, no_instance=False, since=None):
    """返回 [(收到时刻 epoch, 注解里的评估时刻 epoch 或 None, 状态)]。"""
    found = []
    if not os.path.exists(out):
        return found
    with open(out, encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            payload = rec.get("payload") or {}
            for alert in payload.get("alerts") or []:
                labels = alert.get("labels") or {}
                if labels.get("alertname") != alertname:
                    continue
                if (labels.get("probe") or "") != "":
                    continue   # route-probe 只是 C0 路由实验的工具，不是心跳
                if no_instance and (labels.get("instance") or "") != "":
                    continue
                try:
                    got = datetime.datetime.fromisoformat(rec["receivedAt"])
                    recv = time.mktime(got.timetuple())
                except (KeyError, ValueError):
                    recv = time.time()
                if since is not None and recv < since:
                    continue
                desc = (alert.get("annotations") or {}).get("description") or ""
                stamp = None
                hit = BEAT_NUM.search(desc)
                if hit:
                    try:
                        stamp = float(hit.group(1))
                    except ValueError:
                        stamp = None
                found.append((recv, stamp, payload.get("status")))
    return found


def beat_list(out=None):
    """本进程认领的心跳：同名 + 不带 instance + SINCE 之后。"""
    return heartbeats(out or ARGS.beat_out, no_instance=EXPECT_NO_INSTANCE, since=SINCE)


def foreign_beats(out=None):
    """落盘里同名、但带着 instance 的条数，按 instance 归类（只用于说明）。"""
    out = out or ARGS.beat_out
    tally = {}
    if not os.path.exists(out):
        return tally
    with open(out, encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            for alert in (rec.get("payload") or {}).get("alerts") or []:
                labels = alert.get("labels") or {}
                if labels.get("alertname") != WATCHDOG:
                    continue
                inst = labels.get("instance") or ""
                if not inst:
                    continue
                tally[inst] = tally.get(inst, 0) + 1
    return tally


def owned(alerts):
    """判据只认不是探针的记录：探针（带 probe 标）不是事故。"""
    return [a for a in (alerts or []) if not (a.get("labels") or {}).get("probe")]


def probes(alerts):
    """带 probe 标的条数：只用来在 detail 里证明过滤真的在跑。"""
    return [a for a in (alerts or []) if (a.get("labels") or {}).get("probe")]


def inject_presence(alertname, blind=False):
    """反证用：往 AM 灌一条同名告警。默认带 probe 标（该被 D3 排掉）。"""
    now = time.time()
    labels = {"alertname": alertname, "severity": "critical",
              "application": "yichen-monitoring", "bot": "true"}
    if blind:
        labels["instance"] = "presence-probe:9999"
    else:
        labels["probe"] = "watchdog-presence"
    body = [{
        "labels": labels,
        "annotations": {"summary": "presence 反证",
                        "description": "verify-alert-watchdog 的 presence 反证"},
        "startsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60)),
        "endsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 300)),
    }]
    code, _body = http("POST", "{}/api/v2/alerts".format(ARGS.am), body)
    info("反证：往 AM 灌了一条{}同名 {}（HTTP {}）".format(
        "**不带** probe 的" if blind else "带 probe 的", alertname, code))


def cadence(beats):
    """C1 的判据：条数 ≥3、每个间隔落在窗口内。

    只看条数会被两种东西骗过：一次 flush 里的连发（间隔 2 秒）、断了很久之后的补发
    （间隔几百秒）。"注解时刻有没有变"不能当判据——AM 对同一条 firing 做 repeat 时
    推的是它缓存的那份内容，注解时刻**不会变**（本轮实测 3 条全是同一个值），
    那是 131 已论证过的正常行为，新鲜度交给 C2 管。
    """
    gaps = [round(beats[i][0] - beats[i - 1][0], 1) for i in range(1, len(beats))]
    stamps = {round(s, 3) for _r, s, _st in beats if s is not None}
    if len(beats) < 3:
        return False, "只收到 {} 条（要 ≥3 条才够两个间隔）".format(len(beats))
    off = [g for g in gaps if not (CADENCE_MIN <= g <= CADENCE_MAX)]
    if off:
        return False, "间隔 {} 秒，{} 不在 [{:.0f}, {:.0f}] 内".format(
            gaps, off, CADENCE_MIN, CADENCE_MAX)
    return True, "{} 条，间隔 {} 秒，注解时刻 {} 个不同（AM 重推缓存时不变，正常）".format(
        len(beats), gaps, len(stamps))


def inject_cadence(out, gap, n=3, stale=0.0):
    """反证用：往落盘里塞 n 条相隔 gap 秒的假心跳。

    从外部往落盘写没用——C0 判完会擦两遍（第二遍迟 6 秒），外部的写入大概率被擦掉。
    所以反证开关放在脚本内部，擦完之后、C 段之前注入，才真的进了判据。
    时刻用 SINCE 起算，保证不会被时间窗自己滤掉。
    """
    base = SINCE + 1.0
    labels = {"alertname": WATCHDOG, "severity": "none",
              "bot": "false", "application": "yichen-monitoring"}
    with open(out, "a", encoding="utf-8") as fp:
        for i in range(n):
            t = base + gap * i                    # 到达时刻
            stamp_t = t - stale                   # 注解里的评估时刻（lag = stale）
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t))
            rec = {"receivedAt": stamp,
                   "payload": {"version": "4", "status": "firing", "alerts": [{
                       "status": "firing", "labels": labels,
                       # 描述必须带一个像样的"评估时刻"，否则 C2 会因为
                       # "拿不到注解时刻"跟着红——反证 A 只想让 C1 红。
                       "annotations": {"summary": "告警链路心跳",
                                       "description": "评估时刻 {}——cadence 反证注入".format(
                                           repr(stamp_t))},
                       "startsAt": stamp + "Z",
                       "endsAt": "0001-01-01T00:00:00Z"}]}}
            fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
    info("反证：已注入 {} 条相隔 {:.0f} 秒、注解时刻早 {:.0f} 秒的假心跳".format(n, gap, stale))


def probe_route(mark, wait=20.0):
    """往 AM 里塞两条同名告警（一条带 instance、一条不带），看 :9101 收到哪条。

    `mark` 是落盘文件当前长度，只看这之后新写进来的记录。返回 (是否合预期, 说明)。
    期望：带 instance 的 0 条（路由的 `instance=""` 该把它挡在门外）、不带的有 ≥1 条。
    """
    now = datetime.datetime.now(tz=datetime.timezone.utc)

    def post(extra, desc):
        labels = {"alertname": WATCHDOG, "severity": "none", "bot": "false",
                  "application": "yichen-monitoring", "probe": "route-c0"}
        labels.update(extra)
        body = [{
            "labels": labels,
            "annotations": {"summary": "route-probe", "description": desc},
            "startsAt": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
            # 15 秒过期：AM 从收到到真推出来实测能拖到十几秒（group_wait 0s 也要排队）。
            # 不能更久——它在 C 段之前必须已经死了，否则会按 group_interval 反复重推，
            # 而 C 段读的是同一个落盘文件，一条没有数字的假心跳会把 C2 判成"拿不到时刻"。
            "endsAt": (now + datetime.timedelta(seconds=15))
                      .isoformat(timespec="seconds").replace("+00:00", "Z"),
        }]
        code, _resp = http("POST", "{}/api/v2/alerts".format(ARGS.am), body)
        return code

    c1 = post({"instance": "route-probe-inst:9999"}, "route-probe 带 instance")
    c2 = post({}, "route-probe 不带 instance")
    if c1 != 200 or c2 != 200:
        return False, "往 AM 灌探针失败（HTTP {} / {}）".format(c1, c2)
    time.sleep(wait)
    # 探针活着就会被 AM 按 repeat_interval 一直重推：实测过了 endsAt 还能再推 90 秒，
    # 把 C/D 段的心跳记录搅成"没有可解析时刻"。所以判完立刻送 resolved 让它闭嘴。
    silence = [{
        "labels": {"alertname": WATCHDOG, "severity": "none", "bot": "false",
                   "application": "yichen-monitoring", "probe": "route-c0"},
        "annotations": {"summary": "route-probe", "description": "route-probe 收尾"},
        "startsAt": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "endsAt": (now - datetime.timedelta(seconds=1))
                  .isoformat(timespec="seconds").replace("+00:00", "Z"),
    }]
    http("POST", "{}/api/v2/alerts".format(ARGS.am), silence)

    with_inst = without_inst = 0
    if os.path.exists(ARGS.beat_out):
        with open(ARGS.beat_out, encoding="utf-8") as fp:
            fp.seek(mark)
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                for alert in (rec.get("payload") or {}).get("alerts") or []:
                    labels = alert.get("labels") or {}
                    if labels.get("alertname") != WATCHDOG:
                        continue
                    if labels.get("instance") or "":
                        with_inst += 1
                    else:
                        without_inst += 1
    return (not with_inst and without_inst >= 1), \
        "带 instance 的 {} 条（应为 0）、不带的 {} 条（应 ≥1）".format(with_inst, without_inst)


def wait_for(fn, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(1.0)
    return False


def main():
    global ARGS, EXPECT_NO_INSTANCE, SINCE, SKEW, SKEW_REAL, SKEW_RTT, SKEW_ERR
    parser = argparse.ArgumentParser()
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--prom", default=os.environ.get("PROM", "http://127.0.0.1:9090"))
    parser.add_argument("--prom-container", default="yichen-cloud-prometheus-1")
    parser.add_argument("--beat-port", type=int, default=9101)
    parser.add_argument("--sink-port", type=int, default=9099)
    parser.add_argument("--beat-out", default="/tmp/yichen-watchdog.jsonl")
    parser.add_argument("--inject-presence", action="store_true",
                        help="反证用：D3 前往 AM 灌一条带 probe 标的 SelfDown，看排除逻辑在不在")
    parser.add_argument("--blind-presence", action="store_true",
                        help="反证用：配合 --inject-presence，灌的那条**不带** probe 标（老行为）")
    parser.add_argument("--inject-cadence", type=float, default=0.0,
                        help="反证用：在 C 段前往落盘塞 3 条相隔 N 秒的假心跳（0=关）")
    parser.add_argument("--inject-stale", type=float, default=0.0,
                        help="反证用：注入的心跳里注解时刻比到达时刻早 N 秒（配 --inject-cadence）")
    parser.add_argument("--inject-skew", type=float, default=0.0,
                        help="反证用：假装 Prometheus 那台比本机快这么多秒（0=用实测值）。"
                             "容差内被 lag_of 吸收，容差外 C2 直接拒判")
    parser.add_argument("--sink-out", default="/tmp/yichen-wd-sink.jsonl")
    parser.add_argument("--beat-wait", type=float, default=140.0,
                        help="C 段最多等这么久收够 2 条心跳")
    parser.add_argument("--pause", type=float, default=105.0,
                        help="D 段暂停 Prometheus 的秒数")
    parser.add_argument("--fresh-wait", type=float, default=120.0,
                        help="C2 等一条新鲜心跳的上限（AM 重推缓存时手上的几条可能都是旧的）")
    parser.add_argument("--resume-wait", type=float, default=100.0)
    parser.add_argument("--yes", action="store_true", help="会 pause 容器，必须显式确认")
    parser.add_argument("--blind-identity", action="store_true",
                        help="反证开关：退回只按 alertname 认领（等同 137 之前的行为）")
    ARGS = parser.parse_args()

    if not ARGS.yes:
        print("这个脚本会 pause {} 约 {:.0f} 秒。确认请加 --yes。".format(
            ARGS.prom_container, ARGS.pause))
        return 2

    # 先把两台机器的钟差量出来：下面所有秒级判据都在减两个不同机器打的时间戳。
    SKEW, SKEW_RTT, SKEW_ERR = prom_skew()
    SKEW_REAL = SKEW
    if SKEW_ERR:
        info("量不到两机钟差（{}）——判据按 0 处理，秒级阈值此刻没有校准".format(SKEW_ERR))
    else:
        info("两机时钟差 {:+.3f} 秒（往返 {:.0f}ms）——秒级判据按它校准".format(
            SKEW, SKEW_RTT * 1000))
    if ARGS.inject_skew:
        SKEW = ARGS.inject_skew
        info("反证：把钟差改成 {:+.1f} 秒（实测值不用了，容差 {:.0f}）".format(SKEW, CLOCK_SLACK))

    print("=" * 78)
    print("监控自己瞎了，谁去按警铃")
    print("=" * 78)

    # ---------- A 配置层 ----------
    self_job = None
    try:
        with open(PROM_YML, encoding="utf-8") as fp:
            cfg = yaml.safe_load(fp)
        for scrape in cfg.get("scrape_configs") or []:
            if scrape.get("job_name") != "prometheus":
                continue
            for static in scrape.get("static_configs") or []:
                for target in static.get("targets") or []:
                    self_job = str(target)
    except Exception as exc:  # noqa: BLE001
        info("读 {} 失败：{}".format(PROM_YML, exc))
    if self_job and self_job.endswith(":9090"):
        ok("A1 自抓的 job", "job_name: prometheus → {}".format(self_job))
    else:
        bad("A1 自抓的 job", "prometheus.yml 里没有抓自己的 target（读到 {}）".format(self_job))

    rules = {}
    try:
        with open(RULES_YML, encoding="utf-8") as fp:
            for group in yaml.safe_load(fp).get("groups") or []:
                for rule in group.get("rules") or []:
                    if rule.get("alert"):
                        rules[rule["alert"]] = rule
    except Exception as exc:  # noqa: BLE001
        info("读 {} 失败：{}".format(RULES_YML, exc))
    wd = rules.get(WATCHDOG) or {}
    sd = rules.get(SELF_DOWN) or {}
    wd_expr = str(wd.get("expr") or "")
    wd_desc = str(((wd.get("annotations") or {}).get("description")) or "")
    sd_expr = str(sd.get("expr") or "")
    if "timestamp(vector(1))" in wd_expr and "$value" in wd_desc and \
            'up{job="prometheus"}' in sd_expr.replace(" ", ""):
        ok("A2 两条规则", "心跳 expr={}、注解带 $value；自抓 expr={}".format(
            wd_expr.strip(), sd_expr.strip()))
    else:
        bad("A2 两条规则", "心跳/自抓规则不完整：expr={!r} 注解含$value={} 自抓={!r}".format(
            wd_expr.strip(), "$value" in wd_desc, sd_expr.strip()))

    # ---------- B 运行态 ----------
    up, err = prom_query('up{job="prometheus"}')
    if up and float(up[0]["value"][1]) == 1:
        ok("B1 自抓通了", "up{{job=\"prometheus\"}} = 1（instance {}）".format(
            up[0]["metric"].get("instance")))
    else:
        bad("B1 自抓通了", "查不到 up{{job=\"prometheus\"}}=1：{}".format(err or up))

    if ARGS.blind_identity:
        EXPECT_NO_INSTANCE = False
        info("[反证] --blind-identity：只按 alertname 认领，等同 137 之前的行为")
    else:
        info("心跳身份：alertname={} 且不带 instance".format(WATCHDOG))

    live_all = am_alerts(WATCHDOG) or []
    live = [a for a in live_all
            if not EXPECT_NO_INSTANCE or not ((a.get("labels") or {}).get("instance"))]
    if live:
        ok("B2 AM 里有心跳", "{} 条不带 instance 的同名心跳（AM 里同名共 {} 条）".format(
            len(live), len(live_all)))
    else:
        iname = sorted({(a.get("labels") or {}).get("instance") or "-" for a in live_all})
        bad("B2 AM 里有心跳", "AM 里同名 {} 条，没有一条不带 instance（实际 instance：{}）".format(
            len(live_all), iname or "无"))

    # ---------- 起两个接收端 ----------
    # 一个起完就验一个：两条 ensure 都排在两个 start_sink 之后的话，尺子在第一条响
    # 时只会收掉 beat 那个，9099 上的 sink 就成了孤儿（165 的同款问题）。
    beat_proc = start_sink(ARGS.beat_port, ARGS.beat_out, "/tmp/yichen-wd-beat.log")
    # 尺子自证（一）：9101 是 C1/C2 数心跳的那把尺子。它哑了，C1 会报成「心跳没来」。
    # 哨兵是 alertname=YichenSinkGuard，而 heartbeats() 只认领 YichenWatchdog，数不着它；
    # 况且 18 秒后下面会把这个文件清空，它连行都不会留下。
    sink_guard.ensure(ARGS.beat_port, out=ARGS.beat_out, proc=beat_proc)
    sink_proc = start_sink(ARGS.sink_port, ARGS.sink_out, "/tmp/yichen-wd-sink.log")
    # 尺子自证（二）：9099 是 C3「群里不刷屏」那把尺子。它哑了，C3 会因为「读到 0 条」
    # 而漂亮地绿——那正是 161 踩过的假绿。
    sink_guard.ensure(ARGS.sink_port, out=ARGS.sink_out, proc=sink_proc)
    # 接收端冷启动时 AM 会重放上次的通知（130 轮踩过），先空转一会儿再记基线
    time.sleep(18)
    for path in (ARGS.beat_out, ARGS.sink_out):
        with open(path, "w", encoding="utf-8"):
            pass
    SINCE = time.time()
    info("只认 {:.0f} 之后收到的记录".format(SINCE))
    baseline = len(beat_list())
    info("基线：{} 条心跳（落盘已清空）".format(baseline))

    # ---------- C0 路由层：带 instance 的同名告警不该送到 :9101 ----------
    # 心跳路由的 matcher 是 ['alertname="YichenWatchdog"', 'instance=""']。
    # 只验脚本自己的过滤不够：路由这一层要是宽着，别的脚本造的同名探针照样会写进来。
    mark = os.path.getsize(ARGS.beat_out) if os.path.exists(ARGS.beat_out) else 0
    route_ok, route_detail = probe_route(mark)
    if route_ok:
        ok("C0 路由只放真心跳", route_detail)
    else:
        bad("C0 路由只放真心跳", route_detail)
    # AM 的推送可能比 C0 的等待更晚到（实测拖到十几秒），所以擦两遍：
    # 判定完擦一次，再等一会儿擦一次，把迟到的探针痕迹也清掉。
    for _round in (1, 2):
        try:
            with open(ARGS.beat_out, "r+b") as fp:  # 把探针痕迹擦掉，C 段从干净状态起
                fp.truncate(mark)
        except OSError as exc:  # noqa: BLE001
            info("擦探针痕迹失败：{}".format(exc))
        if _round == 1:
            time.sleep(6)

    if ARGS.inject_cadence > 0:
        inject_cadence(ARGS.beat_out, ARGS.inject_cadence, stale=ARGS.inject_stale)

    # ---------- C 心跳会来，而且新鲜 ----------
    want = baseline + 3   # 两个间隔才看得出节拍，一个间隔说明不了什么
    wait_for(lambda: len(beat_list()) >= want, ARGS.beat_wait)
    beats = beat_list()
    foreign = foreign_beats()
    if foreign:
        info("落盘里有 {} 条同名但不属于本进程的心跳，已按 instance 排除：{}".format(
            sum(foreign.values()), foreign))
    cadence_ok, cadence_why = cadence(beats)
    if cadence_ok:
        ok("C1 心跳节拍", cadence_why)
    else:
        bad("C1 心跳节拍", cadence_why)

    # C2 不能判"手上这几条每条都新鲜"：AM 对同一条 firing 会一遍遍重推它缓存的那份内容，
    # 手上的三条常常是同一份缓存——间隔 20 秒、lag 却是递增的（141 主路实测 [48.7, 68.7, 88.7]）。
    # 那种情形上游是活的，只是这一批没赶上新评估。要判的是"能不能等到一条新的"。
    def fresh_now():
        # 下界也要有：lag 是减法，一个"未来时刻"算出来是负数，`<= 40` 会让它变成"最新鲜"。
        # 这正是 142 在 guard 里修的那个病，脚本侧同样存在。
        return [round(lag_of(r, s), 1) for r, s, _st in beat_list()
                if s is not None and -CLOCK_SLACK <= lag_of(r, s) <= FRESH_TIGHT]

    lags = [round(lag_of(r, s), 1) for r, s, _st in beat_list() if s is not None]
    skew_note = "两机时钟差 {:+.3f} 秒（往返 {:.0f}ms，判据已按它校准）".format(SKEW, SKEW_RTT * 1000)
    if abs(SKEW) > CLOCK_SLACK:
        # 秒级阈值在这么大的钟差面前已经没有意义。与其默默用一个自带 60 秒偏置的判据，
        # 不如把"判不了"说出来——142 在 guard 里也是这个立场。
        bad("C2 心跳新鲜",
            "两机时钟差 {:+.1f} 秒（超过容差 {:.0f}，往返 {:.0f}ms）——秒级判据全部不可信，"
            "先校时；不是判不了新鲜，是这么判没有意义".format(
                SKEW, CLOCK_SLACK, SKEW_RTT * 1000))
    else:
        got_fresh = wait_for(fresh_now, ARGS.fresh_wait)
        if got_fresh:
            ok("C2 心跳新鲜",
               "等到了一条 ≤{:.0f} 秒的 {}；全部 {} 秒（最旧 {:.1f} 是 AM 重推的缓存，不算故障）；{}".format(
                   FRESH_TIGHT, fresh_now(), lags, max(lags) if lags else 0.0, skew_note))
        elif not lags:
            bad("C2 心跳新鲜", "拿不到注解时刻——心跳的描述里没有可解析的数字；{}".format(skew_note))
        else:
            bad("C2 心跳新鲜", "{} 秒内没等到 ≤{:.0f} 秒的心跳，手上全部落后 {} 秒；{}".format(
                int(ARGS.fresh_wait), FRESH_TIGHT, lags, skew_note))

    noisy = beat_list(ARGS.sink_out)
    if not noisy:
        ok("C3 群里不刷屏", "本地接收端（:{}）心跳 0 条".format(ARGS.sink_port))
    else:
        bad("C3 群里不刷屏", "本地接收端收到 {} 条心跳，路由没排干净".format(len(noisy)))

    # ---------- D 暂停：心跳照来，但时刻冻住 ----------
    before = len(beat_list())
    t_pause = time.time()
    print("-" * 78)
    print("pause {} {:.0f} 秒".format(ARGS.prom_container, ARGS.pause))
    set_pause(ARGS.prom_container, True)
    try:
        time.sleep(ARGS.pause)
        q_result, q_err = prom_query('up{job="prometheus"}')
        during = beat_list()[before:]
        t_now = time.time()

        if during:
            ok("D1 暂停期间心跳照来", "{} 秒内又收到 {} 条（AM 拿缓存重推，不存在断流）".format(
                int(ARGS.pause), len(during)))
        else:
            bad("D1 暂停期间心跳照来",
                "{} 秒内 0 条——跟「AM 会重推」的预期不符，得回头看 repeat_interval".format(
                    int(ARGS.pause)))

        # 用实测钟差，不用 SKEW：--inject-skew 是 C2 的反证开关，若也减进这里，
        # 反证 A（假装差 60 秒）会把真实的 123 秒算成 63 秒，D2 跟着假红。
        stale = [round(t_now - s - SKEW_REAL, 1) for _r, s, _st in during if s is not None]
        floor = max(STALE_MIN, FRESH_MAX + 10, ARGS.pause * 0.6)
        if stale and min(stale) > floor:
            frozen = sorted({round(s, 3) for _r, s, _st in during if s is not None})
            ok("D2 只有时刻能揭穿", "心跳的注解时刻全停在 {}，落后 {} 秒（下限 {:.0f}）".format(
                frozen, stale, floor))
        elif not stale:
            bad("D2 只有时刻能揭穿",
                "心跳的注解里没有可解析的评估时刻（expr 退化成永远给 1？）")
        else:
            bad("D2 只有时刻能揭穿", "落后 {} 秒，没超过 {:.0f}——时刻还在走，说明上游没停".format(
                stale, floor))

        if ARGS.inject_presence:
            inject_presence(SELF_DOWN, blind=ARGS.blind_presence)
        raw_down = am_alerts(SELF_DOWN)
        self_down = owned(raw_down)
        self_probes = len(probes(raw_down))
        if self_down is not None and not self_down:
            ok("D3 自抓自评救不了自己",
               "暂停期间 Prometheus API {}、AM 里 {} 0 条（另有 {} 条探针被排除）".format(
                   "超时不可达" if q_result is None else "仍可达", SELF_DOWN, self_probes))
        elif self_down:
            bad("D3 自抓自评救不了自己",
                "AM 里出现了 {} 条 {}——它不是 Prometheus 自己评估的吗？".format(
                    len(self_down), SELF_DOWN))
        else:
            bad("D3 自抓自评救不了自己", "查 AM 失败，无法确认")
    finally:
        set_pause(ARGS.prom_container, False)
    print("unpause 完成，等心跳的时刻重新走起来")
    info("暂停前心跳 {} 条".format(before))

    # ---------- E 恢复 ----------
    def fresh_again():
        tail = beat_list()[before + 1:]
        return [lag_of(r, s) for r, s, _st in tail
                if s is not None and -CLOCK_SLACK <= lag_of(r, s) <= FRESH_TIGHT]

    if wait_for(lambda: bool(fresh_again()), ARGS.resume_wait):
        got = fresh_again()
        ok("E1 恢复后时刻重新走", "{} 秒内收到新鲜心跳，落后 {} 秒".format(
            int(ARGS.resume_wait), [round(x, 1) for x in got]))
    else:
        bad("E1 恢复后时刻重新走", "{} 秒内没有新鲜心跳".format(int(ARGS.resume_wait)))

    return finish()


def finish():
    passed = sum(1 for good, _n, _d in results if good)
    total = len(results)
    print("=" * 78)
    print("{} / {} 通过".format(passed, total))
    for good, name, detail in results:
        if not good:
            print("  未通过：{} — {}".format(name, detail))
    print("=" * 78)
    return 0 if passed == total else 1


def guarded():
    try:
        return main()
    except KeyboardInterrupt:
        info("被中断")
        return 130
    except Exception as exc:  # noqa: BLE001
        bad("Z 脚本未预期异常", "{}: {}".format(type(exc).__name__, exc))
        return finish()
    finally:
        stop_sinks()
        if ARGS is not None and paused(ARGS.prom_container):
            set_pause(ARGS.prom_container, False)
            info("finally：{} 已 unpause".format(ARGS.prom_container))


if __name__ == "__main__":
    sys.exit(guarded())
