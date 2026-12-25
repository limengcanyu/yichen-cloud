#!/usr/bin/env python3
"""心跳断了，谁去喊人——132 补的是 131 留下的那个空位。

131 把心跳发到了宿主机 :9101，但那一头挂着的是个哑的落盘器：链路断了没人喊，
等于把死信接收端放在死人手里。这一轮让一个“外人”坐上去：

`scripts/watchdog-guard.py` 监听 :9101，读心跳里那个**评估时刻**（不是收到时间），
超过 `--max-gap` 秒不往前走，就绕过 Alertmanager 和 Prometheus，直接把一条
`YichenAlertPipelineDead` 推给群适配器（:9100）。

九项：
  A1 守护进程起来了，判据是“评估时刻”、上限 120 秒、宽限 240 秒、绑 0.0.0.0
  A0 从**宿主非 loopback 地址**灌一条心跳，它得收下并判成新鲜
     —— 这一项是 132 头三次推全红换来的：guard 一开始绑 127.0.0.1，
        Mac 上 AM 经 Docker Desktop 转发照样进得来，Linux runner 上 AM 从
        docker0 网关（172.17.0.1）连宿主 loopback 直接被拒，于是流水线里 0 条心跳、
        本地 8/8。只从 127.0.0.1 测的判据永远是绿的，必须从容器会来的那个地址测。
  A2 从 Alertmanager 容器里确实够得着它（容器内 wget /status）
  A3 AM 真的把心跳推来了（beats 增长；这一步没来，A0 说明的是 guard 的错，不是链路的错）
  B1 暂停 Prometheus 后，它在 上限 + 40 秒内翻成 alarm
  B2 翻 alarm 时真的往适配器推了一条 firing（绕过了 AM）
  B3 AM 里**查不到**这条告警——证明它没走告警链路
  C1 恢复后翻回 ok，并补一条 resolved
  D1 同一份“陈旧心跳”（到达时间是现在、评估时刻是 300 秒前）喂给两个实例：
     默认判据翻 alarm、`--naive` 判 ok —— 这就是 131 那个坑在新组件上的复现

用法：
    python3 scripts/verify-alert-deadman.py --yes

需要：Prometheus 9090、Alertmanager 9093、宿主机 9100 / 9101 / 9102 空闲、
`yichen-cloud-prometheus-1` 在跑。会 pause / unpause 它（finally 兜底），不写任何配置文件。
"""

import argparse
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
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")

ALERT = "YichenAlertPipelineDead"
WATCHDOG = "YichenWatchdog"

ARGS = None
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


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True)


def http(method, url, body=None, timeout=10):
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


def status_of(port):
    code, body = http("GET", "http://127.0.0.1:{}/status".format(port))
    if code != 200:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def am_alerts(alertname):
    q = urllib.parse.urlencode({"filter": 'alertname="{}"'.format(alertname)})
    code, body = http("GET", "{}/api/v2/alerts?{}".format(ARGS.am, q))
    if code != 200:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def owned(alerts):
    """判据只认不是探针的记录。

    任何验证脚本往 AM 灌的探针都带 probe 标签。不存在性判据（B3）要是数上了别人的同名探针，
    就会假红——看起来"告警走了 AM"，其实那是别人灌的。
    """
    return [a for a in (alerts or []) if not (a.get("labels") or {}).get("probe")]


def probes(alerts):
    """带 probe 标签的条数：只用来在 detail 里证明"过滤真的在跑"。"""
    return [a for a in (alerts or []) if (a.get("labels") or {}).get("probe")]


def inject_presence(alertname, blind=False):
    """反证用：往 AM 灌一条同名告警。

    默认带 `probe` 标签（新约定，B3 该排掉它、仍判绿）；`--blind-probe` 时故意不带——
    那正是约定之前的老行为，B3 会被它骗成红。
    """
    now = time.time()
    labels = {"alertname": alertname, "severity": "critical",
              "application": "yichen-monitoring", "bot": "true"}
    if blind:
        labels["instance"] = "presence-probe:9999"
    else:
        labels["probe"] = "deadman-presence"
    body = [{
        "labels": labels,
        "annotations": {"summary": "presence 反证",
                        "description": "verify-alert-deadman 的 presence 反证"},
        "startsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60)),
        "endsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 300)),
    }]
    code, _body = http("POST", "{}/api/v2/alerts".format(ARGS.am), body)
    info("反证：往 AM 灌了一条{}同名 {}（HTTP {}）".format(
        "**不带** probe 的" if blind else "带 probe 的", alertname, code))


def am_hints():
    """A3 落了的时候，把 AM 侧的现场捞出来——不然只能靠耗时反推，那已经错过一次了。"""
    hints = []
    beats = am_alerts(WATCHDOG)
    if beats is None:
        hints.append("AM API 查 {} 失败".format(WATCHDOG))
    else:
        hints.append("AM 里 {} 共 {} 条".format(WATCHDOG, len(beats)))
    hosts = sh("docker exec {} getent hosts host.docker.internal".format(ARGS.am_container))
    hints.append("容器内 host.docker.internal → {}".format(
        (hosts.stdout or hosts.stderr).strip()[:60] or "(解析不到)"))
    logs = sh("docker logs --since 5m {} 2>&1 | grep -iE 'watchdog|notify|error' | tail -6"
              .format(ARGS.am_container))
    for line in (logs.stdout or "").splitlines()[-6:]:
        hints.append("日志 " + line.strip()[:120])
    return hints


def start(cmd, log):
    proc = subprocess.Popen(cmd, stdout=open(log, "w"), stderr=subprocess.STDOUT)
    PROCS.append(proc)
    return proc


def stop_all():
    for proc in PROCS:
        try:
            proc.send_signal(signal.SIGKILL)
        except OSError:
            pass
    PROCS.clear()
    if ARGS is not None:
        for port in (ARGS.fwd_port, ARGS.guard_port, ARGS.naive_port):
            wait_port_released(port)


def paused(container):
    return sh("docker inspect -f '{{.State.Paused}}' " + container).stdout.strip() == "true"


def set_pause(container, on):
    out = sh("docker {} {}".format("pause" if on else "unpause", container))
    if out.returncode != 0:
        info("docker pause/unpause 未生效（可能已是该状态）：" + out.stderr.strip()[:80])


def wait_for(fn, timeout, step=1.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(step)
    return None


def host_addr():
    """宿主的非 loopback 地址——容器里的 AM 就是从这个方向连过来的。"""
    for cmd in ("ipconfig getifaddr en0", "ipconfig getifaddr en1",
                "hostname -I", "ip -4 -o addr show scope global"):
        out = sh(cmd).stdout.split()
        for token in out:
            ip = token.split("/")[0]
            if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip) and not ip.startswith("127."):
                return ip
    return None


def beat(host, target_port, age=5.0):
    """灌一条心跳：到达时间是现在，内容里的评估时刻是 age 秒前。"""
    stamp = time.time() - age
    payload = {
        "version": "4",
        "status": "firing",
        "alerts": [{
            "status": "firing",
            "labels": {"alertname": WATCHDOG, "severity": "none", "bot": "false",
                       "application": "yichen-monitoring"},
            "annotations": {
                "summary": "告警链路心跳",
                "description": "评估时刻 {:.12e}——这个数字不往前走，就是上游不新鲜了。".format(stamp),
            },
            "startsAt": datetime.now(tz=timezone.utc)
                            .isoformat(timespec="seconds").replace("+00:00", "Z"),
            "endsAt": "0001-01-01T00:00:00Z",
            "generatorURL": "verify-alert-deadman",
        }],
    }
    return http("POST", "http://{}:{}/alert".format(host, target_port), payload)


def stale_beat(target_port, age=300.0):
    """造一条“刚到达、但内容里的时刻是 300 秒前”的心跳，直接塞给某个 guard。"""
    return beat("127.0.0.1", target_port, age)


def main():
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--prom-container", default="yichen-cloud-prometheus-1")
    parser.add_argument("--am-container", default="yichen-cloud-alertmanager-1")
    parser.add_argument("--fwd-port", type=int, default=9100)
    parser.add_argument("--guard-port", type=int, default=9101)
    parser.add_argument("--naive-port", type=int, default=9102)
    parser.add_argument("--max-gap", type=float, default=120.0)
    parser.add_argument("--beat-wait", type=float, default=60.0,
                        help="等 AM 推来第一拍心跳的上限。别再拉到 200：A0 已经从容器方向"
                             "证明 guard 收得下，这里等的是 AM 的时序，60 秒够它重推 4 次")
    parser.add_argument("--pause", type=float, default=190.0)
    parser.add_argument("--resume-wait", type=float, default=60.0,
                        help="unpause 后先等 AM 自己推一回；等不到就自灌一条新鲜心跳，"
                             "别让 AM 的首包时序决定这一项的生死")
    parser.add_argument("--inject-presence", action="store_true",
                        help="反证用：B3 前往 AM 灌一条同名告警，看排除逻辑在不在")
    parser.add_argument("--blind-probe", action="store_true",
                        help="反证用：配合 --inject-presence，灌的那条**不带** probe 标（老行为）")
    parser.add_argument("--yes", action="store_true", help="会 pause 容器，必须显式确认")
    ARGS = parser.parse_args()

    if not ARGS.yes:
        print("这个脚本会 pause {} 约 {:.0f} 秒。确认请加 --yes。".format(
            ARGS.prom_container, ARGS.pause))
        return 2

    print("=" * 78)
    print("心跳断了，谁去喊人")
    print("=" * 78)

    fwd_log = "/tmp/yichen-deadman-fwd.log"
    guard_log = "/tmp/yichen-deadman-guard.log"
    naive_log = "/tmp/yichen-deadman-naive.log"
    start_sink_fwd = [sys.executable, os.path.join(SCRIPTS, "alert-forward.py"),
                      "--port", str(ARGS.fwd_port), "--dry-run", "--verbose",
                      "--feishu", "http://127.0.0.1:9/none"]
    require_free(ARGS.fwd_port, "群适配器")
    # 9101 上可能是 132 故意留守的 guard（它有意不杀，见 port-guard 设计）：那不是残留，
    # 是别人还要用的进程——这里红并指路，比"起不来再查"快。
    require_free(ARGS.guard_port, "guard（132 留守的话见 /tmp/yichen-guard-liveness.pid）")
    require_free(ARGS.naive_port, "naive 落盘器")
    start(start_sink_fwd, fwd_log)
    start([sys.executable, os.path.join(SCRIPTS, "watchdog-guard.py"),
           "--port", str(ARGS.guard_port), "--max-gap", str(ARGS.max_gap),
           "--forward", "http://127.0.0.1:{}/alert".format(ARGS.fwd_port)], guard_log)
    start([sys.executable, os.path.join(SCRIPTS, "watchdog-guard.py"),
           "--port", str(ARGS.naive_port), "--max-gap", str(ARGS.max_gap), "--naive",
           "--forward", "http://127.0.0.1:{}/alert".format(ARGS.fwd_port)], naive_log)

    if not wait_for(lambda: status_of(ARGS.guard_port), 30):
        bad("A1 守护进程起来了", "30 秒内 :{} 没有 /status".format(ARGS.guard_port))
        return finish()
    guard = status_of(ARGS.guard_port)
    if (abs(float(guard.get("maxGap", 0)) - ARGS.max_gap) < 0.5
            and abs(float(guard.get("grace", 0)) - 240.0) < 0.5
            and guard.get("bind") == "0.0.0.0" and not guard.get("naive")):
        ok("A1 守护进程起来了", "判据=评估时刻，上限 {:.0f} 秒，宽限 {:.0f} 秒，绑 {}，状态 {}".format(
            guard["maxGap"], guard["grace"], guard["bind"], guard["state"]))
    else:
        bad("A1 守护进程起来了", "上线参数不对：{}".format(guard))

    # ---------- A0 从容器会来的那个地址，敲得进来吗 ----------
    # 这一项就是 132 头三次推全红的原因：guard 绑的是 127.0.0.1，本地 Docker Desktop
    # 把 host.docker.internal 转发到 loopback 所以进得来，Linux runner 上 AM 从 docker0
    # 网关连宿主 loopback 直接被拒。只从 127.0.0.1 测的判据，永远发现不了这件事。
    lan = host_addr()
    if not lan:
        info("拿不到宿主非 loopback 地址，A0 跳过——但这条判据就是为了它才有的，别长期靠跳过")
    else:
        code, _body = beat(lan, ARGS.guard_port, age=5.0)
        snap = wait_for(lambda: status_of(ARGS.guard_port)
                        if int((status_of(ARGS.guard_port) or {}).get("beats") or 0) >= 1
                        and (status_of(ARGS.guard_port) or {}).get("state") == "ok" else None, 10)
        snap = snap or status_of(ARGS.guard_port) or {}
        if code == 200 and int(snap.get("beats") or 0) >= 1 and snap.get("state") == "ok":
            ok("A0 容器方向的连接进得来", "从 {}:{} 灌了一条（评估时刻=5 秒前），"
                                        "它收下、判 ok、beats={}".format(
                                            lan, ARGS.guard_port, snap.get("beats")))
        else:
            bad("A0 容器方向的连接进得来",
                "从 {}:{} 灌心跳 HTTP={}、beats={}、state={}——绑 loopback 的话容器里永远够不着".format(
                    lan, ARGS.guard_port, code, snap.get("beats"), snap.get("state")))
            info("入口都不通，B/C/D 的结论没有意义，先修绑定地址")
            return finish()

    # ---------- A2 从 Alertmanager 容器里确实够得着 ----------
    probe = sh("docker exec {} wget -q -T 5 -O- http://host.docker.internal:{}/status"
               .format(ARGS.am_container, ARGS.guard_port))
    if probe.returncode == 0 and '"beats"' in probe.stdout:
        ok("A2 容器里够得着它", "{} 内 wget host.docker.internal:{} 拿到 /status".format(
            ARGS.am_container, ARGS.guard_port))
    else:
        bad("A2 容器里够得着它", "容器内探测失败 rc={}：{}".format(
            probe.returncode, (probe.stderr or probe.stdout).strip()[:120]))

    # ---------- A3 AM 真的把心跳推来了 ----------
    base = int((status_of(ARGS.guard_port) or {}).get("beats") or 0)
    snap = wait_for(lambda: status_of(ARGS.guard_port)
                    if int((status_of(ARGS.guard_port) or {}).get("beats") or 0) > base else None,
                    ARGS.beat_wait)
    snap = snap or status_of(ARGS.guard_port) or {}
    if int(snap.get("beats") or 0) > base:
        ok("A3 AM 真的把心跳推来了", "{} 秒内 beats {} → {}，评估时刻 {}".format(
            int(ARGS.beat_wait), base, snap.get("beats"), snap.get("lastStamp")))
        if snap.get("state") != "ok":
            bad("A3 顺带：正常时判为新鲜", "state={}、gap={}——正常时就判成断链了".format(
                snap.get("state"), snap.get("gap")))
        else:
            info("A3 顺带：收到真心跳后 judge=ok、gap={} 秒（断链阈值 {:.0f}，只作参考）".format(
                snap.get("gap"), ARGS.max_gap))
    else:
        bad("A3 AM 真的把心跳推来了", "{} 秒内 beats 停在 {}（A0/A2 都通，那是 AM 侧没推）".format(
            int(ARGS.beat_wait), base))
        for line in am_hints():
            info("  AM: " + line)

    naive_snap = status_of(ARGS.naive_port) or {}
    if naive_snap.get("state") != "ok":
        info("退化实例还没收到心跳（{}），D1 会单独喂它".format(naive_snap.get("note")))

    # ---------- B 断链：翻 alarm 并绕过 AM 推群 ----------
    print("-" * 78)
    print("pause {} {:.0f} 秒".format(ARGS.prom_container, ARGS.pause))
    set_pause(ARGS.prom_container, True)
    try:
        deadline = ARGS.pause + 40.0
        found = wait_for(
            lambda: (status_of(ARGS.guard_port) or {}).get("state") == "alarm", deadline)
        snap = status_of(ARGS.guard_port) or {}
        if found:
            ok("B1 断链时翻成 alarm", "{} 秒内报警：{}".format(int(deadline), snap.get("note")))
        else:
            bad("B1 断链时翻成 alarm", "{} 秒内仍是 {}（{}）".format(
                int(deadline), snap.get("state"), snap.get("note")))

        pushed = wait_for(
            lambda: "已推群 firing" in open(guard_log, encoding="utf-8").read(), 20)
        fwd_text = open(fwd_log, encoding="utf-8").read()
        if pushed and "告警链路心跳断了" in fwd_text:
            ok("B2 真的推到了群适配器", "guard 日志有「已推群 firing」，适配器收到这条文案")
        else:
            bad("B2 真的推到了群适配器", "guard 推群={}，适配器日志命中={}".format(
                bool(pushed), "告警链路心跳断了" in fwd_text))

        if ARGS.inject_presence:
            inject_presence(ALERT, blind=ARGS.blind_probe)
        raw = am_alerts(ALERT)
        bypass = owned(raw)
        excl = len(probes(raw))
        if raw is not None and not bypass:
            ok("B3 没走 Alertmanager", "AM 里查不到 {}（绕过了告警链路），另有 {} 条探针被排除".format(
                ALERT, excl))
        elif bypass:
            bad("B3 没走 Alertmanager", "AM 里居然有 {} 条 {}——它不该经过 AM{}".format(
                len(bypass), ALERT,
                "（其中 {} 条带 probe 标，本应被排除；先查过滤是不是没生效）".format(excl)
                if excl else ""))
        else:
            bad("B3 没走 Alertmanager", "查 AM 失败，无法确认")
    finally:
        set_pause(ARGS.prom_container, False)

    # ---------- C 恢复 ----------
    t_resume = time.time()
    back = wait_for(
        lambda: (status_of(ARGS.guard_port) or {}).get("state") == "ok", ARGS.resume_wait)
    how = "unpause 后 AM 自己推回来的"
    if not back:
        # AM 的时序不该成为这一项的判据：C1 验的是"新鲜的时刻进来，它会不会翻回去"。
        # unpause 后 AM 迟迟不来（首包慢、组内无变更、或者 A3 那条本来就没通），
        # 就自己灌一条新鲜的顶上——判据仍是 guard 自己的状态机和推群日志。
        how = "脚本自灌一条新鲜心跳（AM 那 {} 秒没推来）".format(int(ARGS.resume_wait))
        beat("127.0.0.1", ARGS.guard_port, age=3.0)
        back = wait_for(
            lambda: (status_of(ARGS.guard_port) or {}).get("state") == "ok", 20)
    waited = round(time.time() - t_resume, 1)
    after = status_of(ARGS.guard_port) or {}
    info("恢复等待：{} 秒后 state={}、gap={}".format(waited, after.get("state"), after.get("gap")))
    guard_text = open(guard_log, encoding="utf-8").read()
    if back and "已推群 resolved" in guard_text:
        ok("C1 恢复后翻回 ok 并补 resolved", "{} 秒内回到 ok（gap={}，{}），日志有「已推群 resolved」".format(
            waited, after.get("gap"), how))
    else:
        bad("C1 恢复后翻回 ok 并补 resolved", "回到 ok={}（{}），resolved 日志={}".format(
            bool(back), how, "已推群 resolved" in guard_text))

    # ---------- D1 同一份陈旧心跳，两种判据 ----------
    before_sent = int((status_of(ARGS.guard_port) or {}).get("sent") or 0)
    stale_beat(ARGS.guard_port)
    stale_beat(ARGS.naive_port)
    time.sleep(3)
    strict = status_of(ARGS.guard_port) or {}
    naive = status_of(ARGS.naive_port) or {}
    # 判据看 gap 而不只看 state：Prometheus 已经恢复，AM 每分钟还会推一条真心跳，
    # 万一这几秒里来了一条，state 会被刷回 ok，但 gap 已经把两边的分水岭说明白了。
    strict_gap = strict.get("gap") or 0
    naive_gap = naive.get("gap")
    if strict_gap > ARGS.max_gap and naive_gap is not None and naive_gap <= 10:
        ok("D1 只看「有没有」就会被念旧骗",
           "同一份心跳（到达=现在、评估时刻=300 秒前）：默认判 {} 秒、--naive 判 {} 秒".format(
               strict_gap, naive_gap))
    else:
        bad("D1 只看「有没有」就会被念旧骗",
            "默认判 {}（gap={}）、naive 判 {}（gap={}）——两种判据没分开".format(
                strict.get("state"), strict.get("gap"), naive.get("state"), naive.get("gap")))
    info("D1 顺带：默认实例因这条陈旧心跳又推了 {} 条".format(
        int(strict.get("sent") or 0) - before_sent))

    return finish()


def finish():
    passed = sum(1 for good, _n, _d in results if good)
    print("=" * 78)
    print("{} / {} 通过".format(passed, len(results)))
    for good, name, detail in results:
        if not good:
            print("  未通过：{} — {}".format(name, detail))
    print("=" * 78)
    return 0 if passed == len(results) else 1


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
        stop_all()
        if ARGS is not None and paused(ARGS.prom_container):
            set_pause(ARGS.prom_container, False)
            info("finally：{} 已 unpause".format(ARGS.prom_container))


if __name__ == "__main__":
    sys.exit(guarded())
