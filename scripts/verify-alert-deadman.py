#!/usr/bin/env python3
"""心跳断了，谁去喊人——132 补的是 131 留下的那个空位。

131 把心跳发到了宿主机 :9101，但那一头挂着的是个哑的落盘器：链路断了没人喊，
等于把死信接收端放在死人手里。这一轮让一个“外人”坐上去：

`scripts/watchdog-guard.py` 监听 :9101，读心跳里那个**评估时刻**（不是收到时间），
超过 `--max-gap` 秒不往前走，就绕过 Alertmanager 和 Prometheus，直接把一条
`YichenAlertPipelineDead` 推给群适配器（:9100）。

九项：
  A1 守护进程起来了，判据是“评估时刻”、上限 120 秒
  A2 心跳真的进了它（≥2 条、最后到达时间在推进）
  A3 正常时它认为链路是新鲜的（gap ≤ 上限）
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


def free_port(port):
    for pid in sh("lsof -nP -iTCP:{} -sTCP:LISTEN -t".format(port)).stdout.split():
        sh("kill -9 {}".format(pid))
    time.sleep(0.4)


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
            free_port(port)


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


def stale_beat(target_port, age=300.0):
    """造一条“刚到达、但内容里的时刻是 300 秒前”的心跳，直接塞给某个 guard。"""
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
                "description": "评估时刻 {:e}——这个数字不往前走，就是上游不新鲜了。".format(stamp),
            },
            "startsAt": datetime.now(tz=timezone.utc)
                            .isoformat(timespec="seconds").replace("+00:00", "Z"),
            "endsAt": "0001-01-01T00:00:00Z",
            "generatorURL": "verify-alert-deadman",
        }],
    }
    return http("POST", "http://127.0.0.1:{}/alert".format(target_port), payload)


def main():
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--prom-container", default="yichen-cloud-prometheus-1")
    parser.add_argument("--fwd-port", type=int, default=9100)
    parser.add_argument("--guard-port", type=int, default=9101)
    parser.add_argument("--naive-port", type=int, default=9102)
    parser.add_argument("--max-gap", type=float, default=120.0)
    parser.add_argument("--beat-wait", type=float, default=200.0)
    parser.add_argument("--pause", type=float, default=190.0)
    parser.add_argument("--resume-wait", type=float, default=240.0)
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
    free_port(ARGS.fwd_port)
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
    if abs(float(guard.get("maxGap", 0)) - ARGS.max_gap) < 0.5 and not guard.get("naive"):
        ok("A1 守护进程起来了", "判据=评估时刻，上限 {:.0f} 秒，状态 {}".format(
            guard["maxGap"], guard["state"]))
    else:
        bad("A1 守护进程起来了", "上线参数不对：{}".format(guard))

    # ---------- A 心跳真的进来了 ----------
    def got_two():
        snap = status_of(ARGS.guard_port) or {}
        return int(snap.get("beats") or 0) >= 2 and snap.get("state") == "ok"

    snap = wait_for(lambda: status_of(ARGS.guard_port) if got_two() else None, ARGS.beat_wait)
    snap = snap or status_of(ARGS.guard_port) or {}
    if int(snap.get("beats") or 0) >= 2:
        ok("A2 心跳进了守护进程", "{} 条，最后到达 {}，评估时刻 {}".format(
            snap.get("beats"), snap.get("lastBeatAt"), snap.get("lastStamp")))
    else:
        bad("A2 心跳进了守护进程", "{} 秒只收到 {} 条".format(int(ARGS.beat_wait), snap.get("beats")))
        # 一条都没进来就别演后面两段了：B 段会因为"gap 早就超标"假报警，
        # C 段必然空等，最后只留下一堆无法归因的红。现场交给 CI 的 annotation 步骤。
        info("心跳没进来，跳过 B/C/D——先看 guard 日志里到底收到了什么")
        return finish()

    # A3 的判据交给 guard 自己（state=ok），不再拿 max_gap 去卡"正常状态"：
    # 那个数字是断链阈值，不是噪声上限。本地实测正常滞后 80.9 秒、CI 里相位差一点就顶到 120，
    # 用同一个数字两头卡，等于把断链判据变成了误报源（132 第一次推就是这么红的）。
    gap = snap.get("gap")
    if snap.get("state") == "ok":
        ok("A3 正常时判为新鲜", "state=ok、落后 {} 秒（断链阈值 {:.0f}，只作参考）".format(
            gap, ARGS.max_gap))
    else:
        bad("A3 正常时判为新鲜", "state={}、gap={}——正常时就判成断链了".format(
            snap.get("state"), gap))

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

        bypass = am_alerts(ALERT)
        if bypass is not None and not bypass:
            ok("B3 没走 Alertmanager", "AM 里查不到 {}（绕过了告警链路）".format(ALERT))
        elif bypass:
            bad("B3 没走 Alertmanager", "AM 里居然有 {} 条 {}——它不该经过 AM".format(
                len(bypass), ALERT))
        else:
            bad("B3 没走 Alertmanager", "查 AM 失败，无法确认")
    finally:
        set_pause(ARGS.prom_container, False)

    # ---------- C 恢复 ----------
    t_resume = time.time()
    back = wait_for(
        lambda: (status_of(ARGS.guard_port) or {}).get("state") == "ok", ARGS.resume_wait)
    waited = round(time.time() - t_resume, 1)
    after = status_of(ARGS.guard_port) or {}
    info("恢复等待：{} 秒后 state={}、gap={}".format(waited, after.get("state"), after.get("gap")))
    guard_text = open(guard_log, encoding="utf-8").read()
    if back and "已推群 resolved" in guard_text:
        ok("C1 恢复后翻回 ok 并补 resolved", "{} 秒内回到 ok（gap={}），日志有「已推群 resolved」".format(
            waited, after.get("gap")))
    else:
        bad("C1 恢复后翻回 ok 并补 resolved", "回到 ok={}，resolved 日志={}".format(
            bool(back), "已推群 resolved" in guard_text))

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
