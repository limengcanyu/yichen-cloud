#!/usr/bin/env python3
"""guard 自己挂了，谁去喊人——133 补的是 132 剩下的那一跳。

132 让一个"外人"坐在 :9101 上收心跳：上游（Prometheus / Alertmanager）死了，
它绕过 AM 直接推群。可它自己一死，链条
`Prometheus → AM → guard → 群` 就断在最后一跳，群里一片安静——和 130 一模一样。

这一轮把那一跳交给 Prometheus：guard 暴露 `/metrics`，`prometheus.yml` 加一个
`job_name: watchdog-guard`，规则 `up{job="watchdog-guard"} == 0` 报
`YichenWatchdogGuardDown`（`bot="true"`，走正常告警通道进群）。于是两条链路互补：

    上游死  → guard 喊（绕过 AM，132 的 B3 已证 AM 里查不到）
    guard 死 → Prometheus 抓不到 → AM 喊（这一轮）
    两边一起死（宿主机断电、Docker 整个没了）→ 谁都不喊，这是认下的边界

九项：
  A0 `/metrics` 读得出来，三个关键指标都在
  A1 Prometheus 抓到了它（`up{job="watchdog-guard"} == 1`）
  A2 指标是活的（自灌一条心跳后 `beats_total ≥ 1`、`state{state="ok"} == 1`）
  B1 杀掉它，`up` 变 0
  B2 规则响起来（`ALERTS{alertname="YichenWatchdogGuardDown"}` 进 firing）
  B3 AM 里查得到这条告警（它走的是正常通道，和 132 的 B3 正好相反）
  B4 群里真收到（适配器 dry-run 日志里有「死信守护进程没了」）
  C1 拉回来：`up` 回 1、告警消失、适配器收到恢复
  D1 反证：guard 活着但在 alarm —— `up` 仍是 1、这条规则**不响**。
     它响的是"人不在"，不是"人在喊"；拿 `yichen_watchdog_state{alarm}` 去做规则，
     就会在 guard 正在替你喊的时候再喊一次。

用法：
    python3 scripts/verify-alert-guard-liveness.py --yes

需要：Prometheus 9090（已加载 `job_name: watchdog-guard`）、Alertmanager 9093、
宿主机 9100 / 9101 空闲。会真 kill 一次自己起的 guard 再拉起来，不动任何别人的容器。
"""

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")

ALERT = "YichenWatchdogGuardDown"
JOB = "watchdog-guard"
# 只给自己看：留守 guard 的 pid。清理时只认这一个，别的进程一律不动。
GUARD_PID_FILE = "/tmp/yichen-guard-liveness.pid"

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


def prom(expr):
    """跑一条 PromQL，返回 [{'metric':..., 'value': float}]。"""
    q = urllib.parse.urlencode({"query": expr})
    code, body = http("GET", "{}/api/v1/query?{}".format(ARGS.prom, q))
    if code != 200:
        return None
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    out = []
    for item in payload.get("data", {}).get("result") or []:
        try:
            out.append({"metric": item.get("metric") or {}, "value": float(item["value"][1])})
        except (KeyError, IndexError, ValueError):
            continue
    return out


def prom_one(expr):
    got = prom(expr)
    if not got:
        return None
    return got[0]["value"]


def am_alerts():
    q = urllib.parse.urlencode({"filter": 'alertname="{}"'.format(ALERT)})
    code, body = http("GET", "{}/api/v2/alerts?{}".format(ARGS.am, q))
    if code != 200:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def owned(alerts):
    """判据只认不是探针的记录：探针不是事故，存在性判据数上别人的探针就会假绿。"""
    return [a for a in (alerts or []) if not (a.get("labels") or {}).get("probe")]


def probes(alerts):
    """带 probe 标的条数：只用来在 detail 里证明过滤真的在跑。"""
    return [a for a in (alerts or []) if (a.get("labels") or {}).get("probe")]


def inject_presence(alertname, blind=False):
    """反证用：往 AM 灌一条同名 GuardDown。带 probe 标的那条必须被 B3 排掉。"""
    now = time.time()
    labels = {"alertname": alertname, "severity": "critical",
              "application": "yichen-monitoring", "bot": "true"}
    if blind:
        labels["instance"] = "presence-probe:9999"
    else:
        labels["probe"] = "guard-presence"
    body = [{
        "labels": labels,
        "annotations": {"summary": "presence 反证",
                        "description": "verify-alert-guard-liveness 的 presence 反证"},
        "startsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60)),
        "endsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 300)),
    }]
    code, _body = http("POST", "{}/api/v2/alerts".format(ARGS.am), body)
    info("反证：往 AM 灌了一条{}同名 {}（HTTP {}）".format(
        "**不带** probe 的" if blind else "带 probe 的", alertname, code))


def beat(target_port, age=5.0):
    """灌一条心跳：到达时间是现在，注解里的评估时刻是 age 秒前（精度要写全，见 132）。"""
    stamp = time.time() - age
    payload = {
        "version": "4",
        "status": "firing",
        "alerts": [{
            "status": "firing",
            "labels": {"alertname": "YichenWatchdog", "severity": "none", "bot": "false",
                       "application": "yichen-monitoring"},
            "annotations": {
                "summary": "告警链路心跳",
                "description": "评估时刻 {:.12e}——这个数字不往前走，就是上游不新鲜了。".format(stamp),
            },
            "startsAt": datetime.now(tz=timezone.utc)
                            .isoformat(timespec="seconds").replace("+00:00", "Z"),
            "endsAt": "0001-01-01T00:00:00Z",
            "generatorURL": "verify-alert-guard-liveness",
        }],
    }
    return http("POST", "http://127.0.0.1:{}/alert".format(target_port), payload)


def start_guard(guard_log):
    proc = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "watchdog-guard.py"),
         "--port", str(ARGS.guard_port), "--bind", "0.0.0.0",
         "--forward", "http://127.0.0.1:{}/alert".format(ARGS.fwd_port)],
        stdout=open(guard_log, "a"), stderr=subprocess.STDOUT)
    PROCS.append(proc)
    return proc


def guard_metric_from(body, name, label=None):
    """从一段 /metrics 文本里读一个值。端口由调用方决定（D2 要读独立实例）。"""
    want = '{}="{}"'.format(label[0], label[1]) if label else None
    for line in (body or "").splitlines():
        if not line.startswith(name + "{") and not line.startswith(name + " "):
            continue
        if want and want not in line:
            continue
        try:
            return float(line.rsplit(" ", 1)[1])
        except (IndexError, ValueError):
            return None
    return None


def guard_metric(name, label=None):
    """直连 guard 的 /metrics 读一个值。

    为什么不经 Prometheus：scrape 15 秒一轮，而 guard 的状态是**瞬态**——
    AM 一直在推真心跳，灌一条陈旧心跳把状态翻成 alarm 之后，下一拍真心跳就把它
    翻回 ok。经 Prometheus 读，抓到的永远是上一轮的 ok（133 的 A2/D1 就是这么偶发红的）。
    """
    code, body = http("GET", "http://127.0.0.1:{}/metrics".format(ARGS.guard_port), timeout=5)
    if code != 200:
        return None
    return guard_metric_from(body, name, label)


def wait_for(fn, timeout, step=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(step)
    return None


def clear_own_guard(port):
    """只清**自己上一轮留守**的 guard：pid 记在文件里，且那个 pid 确实占着这个端口。

    别的地方一律不杀（见 docs/design/port-guard.md）。留守是 132 有意为之：
    finally 一 kill，`up` 变 0，1 分钟后多一条假告警。以前靠"下一个脚本 free_port 掉"
    收尾，现在改成"只认自己记过的 pid"，误杀从"任意占端口者"缩到"自己的上一个进程"。
    """
    try:
        with open(GUARD_PID_FILE, encoding="utf-8") as fp:
            pid = int(fp.read().strip())
    except (OSError, ValueError):
        pid = None
    if pid and _port_busy(port):
        holders = sh("lsof -nP -iTCP:{} -sTCP:LISTEN -t".format(port)).stdout.split()
        if str(pid) in holders:
            sh("kill -9 {}".format(pid))
            info("清掉自己上一轮留守的 guard（pid {}）".format(pid))
            time.sleep(0.4)
    require_free(port, "guard")


def leave_guard(guard_log):
    """脚本结束后让 guard 继续跑。

    否则 finally 一 kill，`up` 变 0，1 分钟后 Prometheus 会老老实实报一条
    `YichenWatchdogGuardDown`——真规则、假事故。那比没有告警更糟：后续步骤（比如
    「停服务到群里看到要多久」）的基线里会凭空多一条无关告警。留守进程的 pid 记在
    `GUARD_PID_FILE` 里，下次只清这一个。
    """
    clear_own_guard(ARGS.guard_port)
    proc = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "watchdog-guard.py"),
         "--port", str(ARGS.guard_port), "--bind", "0.0.0.0",
         "--forward", "http://127.0.0.1:{}/alert".format(ARGS.fwd_port)],
        stdout=open(guard_log, "a"), stderr=subprocess.STDOUT, start_new_session=True)
    try:
        with open(GUARD_PID_FILE, "w", encoding="utf-8") as fp:
            fp.write(str(proc.pid))
    except OSError:
        pass
    info("guard 留守 :{}（pid {}）：脚本结束不该让 up 变 0，否则 1 分钟后多一条假告警".format(
        ARGS.guard_port, proc.pid))
    return proc


def stop_all():
    for proc in PROCS:
        try:
            proc.send_signal(signal.SIGKILL)
        except OSError:
            pass
    PROCS.clear()
    if ARGS is not None:
        for port in (ARGS.fwd_port, ARGS.guard_port):
            wait_port_released(port)


clock_log = "/tmp/yichen-guard-liveness-clock.log"


def main():
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--prom", default=os.environ.get("PROM", "http://127.0.0.1:9090"),
                        help="D3 里交给 guard 当校准源")
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--fwd-port", type=int, default=9100)
    parser.add_argument("--guard-port", type=int, default=9101)
    parser.add_argument("--scrape-wait", type=float, default=90.0)
    parser.add_argument("--fire-wait", type=float, default=200.0)
    parser.add_argument("--recover-wait", type=float, default=150.0)
    parser.add_argument("--clock-port", type=int, default=9104,
                        help="D2 时钟反证用的独立 guard 实例端口（:9101 上有 AM 的真心跳，判不准）")
    parser.add_argument("--inject-presence", action="store_true",
                        help="反证用：往 AM 灌一条带 probe 标、同名的 GuardDown，看 B3 会不会被它顶绿")
    parser.add_argument("--blind-calibrate", action="store_true",
                        help="D3 反证：让 guard 不校准，校准源停掉时它就没法察觉自己的判据已经失效")
    parser.add_argument("--prom-container", default="yichen-cloud-prometheus-1",
                        help="D3 要 pause 它：校准源就是它，停掉时 guard 必须说出\"我不知道\"")
    parser.add_argument("--blind-clock", action="store_true",
                        help="反证用：让 D2 的实例以 --clock-slack 99999 起，看 D2 会不会红")
    parser.add_argument("--yes", action="store_true", help="会真 kill 自己起的 guard，必须显式确认")
    ARGS = parser.parse_args()

    if not ARGS.yes:
        print("这个脚本会起一个 guard 再 kill 掉它，确认请加 --yes。")
        return 2

    print("=" * 78)
    print("guard 自己挂了，谁去喊人")
    print("=" * 78)

    fwd_log = "/tmp/yichen-guard-liveness-fwd.log"
    guard_log = "/tmp/yichen-guard-liveness-guard.log"
    for path in (fwd_log, guard_log, clock_log):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    require_free(ARGS.fwd_port, "群适配器")
    clear_own_guard(ARGS.guard_port)
    fwd = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "alert-forward.py"),
         "--port", str(ARGS.fwd_port), "--dry-run", "--verbose",
         "--feishu", "http://127.0.0.1:9/none"],
        stdout=open(fwd_log, "w"), stderr=subprocess.STDOUT)
    PROCS.append(fwd)
    guard_proc = start_guard(guard_log)

    # ---------- A0 /metrics 读得出来 ----------
    def metrics_text():
        code, body = http("GET", "http://127.0.0.1:{}/metrics".format(ARGS.guard_port), timeout=5)
        return body if code == 200 else None

    wait_for(metrics_text, 20)
    code, body = http("GET", "http://127.0.0.1:{}/metrics".format(ARGS.guard_port), timeout=5)
    need = ("yichen_watchdog_state", "yichen_watchdog_beats_total",
            "yichen_watchdog_gap_seconds", "yichen_watchdog_sent_total")
    missing = [n for n in need if n not in (body or "")]
    if code == 200 and not missing:
        ok("A0 /metrics 读得出来", "四项指标都在（state / beats_total / gap_seconds / sent_total）")
    else:
        bad("A0 /metrics 读得出来", "HTTP={}，缺 {}".format(code, missing or "全部"))
        info("没有 /metrics，Prometheus 就只能看到 up=0 或干脆看不到 target，后面不用演了")
        return finish()

    # ---------- A1 Prometheus 抓到了它 ----------
    up = wait_for(lambda: prom_one('up{job="%s"} == 1' % JOB), ARGS.scrape_wait)
    if up == 1:
        ok("A1 Prometheus 抓到了它", 'up{job="%s"} == 1（scrape 间隔 15 秒）' % JOB)
    else:
        bad("A1 Prometheus 抓到了它", "{} 秒内 up 不是 1（当前 {}）——先看 targets 页".format(
            int(ARGS.scrape_wait), up))

    # ---------- A2 指标是活的 ----------
    # 直连读，不经 Prometheus：AM 在同时推真心跳，经 scrape 读到的是上一轮的旧状态。
    beat(ARGS.guard_port, age=5.0)
    ok_seen = wait_for(lambda: guard_metric("yichen_watchdog_state", ("state", "ok")) == 1, 20)
    beats = guard_metric("yichen_watchdog_beats_total")
    if beats is not None and beats >= 1 and ok_seen:
        ok("A2 指标是活的", "beats_total={}、state{{state=\"ok\"}}=1（灌了一条 5 秒前的心跳，直连 /metrics）".format(
            int(beats)))
    else:
        bad("A2 指标是活的", "beats_total={}、state{{ok}} 翻成 1={}——抓到了但指标没动".format(beats, bool(ok_seen)))

    # ---------- B1 杀掉它 ----------
    try:
        guard_proc.kill()
    except OSError:
        pass
    wait_port_released(ARGS.guard_port)
    # 注意别写成 wait_for(lambda: prom_one('up{job="x"} == 0'))：PromQL 的 `== 0` 会返回
    # 值为 0 的序列，Python 里 0.0 是假值，wait_for 会一路等到超时。
    gone = wait_for(lambda: prom_one('up{job="%s"}' % JOB) == 0, ARGS.scrape_wait)
    if gone:
        ok("B1 杀掉它，up 变 0", "kill 之后 {} 秒内 up=0（scrape 抓到的是连接被拒）".format(
            int(ARGS.scrape_wait)))
    else:
        bad("B1 杀掉它，up 变 0", "{} 秒内 up 没变 0".format(int(ARGS.scrape_wait)))

    # ---------- B2 规则响起来 ----------
    firing = wait_for(
        lambda: prom_one('ALERTS{alertname="%s",alertstate="firing"}' % ALERT) == 1, ARGS.fire_wait)
    if firing:
        ok("B2 规则响起来", "{} 秒内 {} 进 firing（up=0 满 for: 1m）".format(
            int(ARGS.fire_wait), ALERT))
    else:
        bad("B2 规则响起来", "{} 秒内 ALERTS 里没有 {} 的 firing".format(int(ARGS.fire_wait), ALERT))

    # ---------- B3 AM 里查得到 ----------
    if ARGS.inject_presence:
        inject_presence(ALERT, blind=False)
    got = wait_for(lambda: owned(am_alerts()), 60)
    alerts = owned(got or am_alerts())
    excl = len(probes(am_alerts()))
    if alerts:
        ok("B3 AM 里查得到这条告警",
           "AM 里 {} 共 {} 条——它走的是正常通道（和 132 的 B3 正好相反），另有 {} 条探针被排除".format(
               ALERT, len(alerts), excl))
    else:
        bad("B3 AM 里查得到这条告警", "AM 里查不到 {}——Prometheus 没推过去，或路由没匹配到".format(ALERT))

    # ---------- B4 群里真收到 ----------
    # 别读一次就判：AM 的 group_wait 5 秒、加上投递重试，日志往往晚十几秒才落。
    # 一次性读会在「适配器刚起来、日志还是 49 字节 banner」那一刻判死（CI 就栽在这）。
    def fwd_has_guard_down():
        if not os.path.exists(fwd_log):
            return False
        return "死信守护进程没了" in open(fwd_log, encoding="utf-8").read()

    if wait_for(fwd_has_guard_down, 90):
        ok("B4 群里真收到", "适配器日志里有「死信守护进程没了」——bot=\"true\" 走了 group-bot 路由")
    else:
        size = os.path.getsize(fwd_log) if os.path.exists(fwd_log) else 0
        bad("B4 群里真收到", "等了 90 秒适配器日志里仍没有这条文案（日志 {} 字节）".format(size))

    # ---------- C1 拉回来 ----------
    start_guard(guard_log)
    back = wait_for(lambda: prom_one('up{job="%s"} == 1' % JOB) == 1, ARGS.recover_wait)
    cleared = wait_for(
        lambda: prom_one('ALERTS{alertname="%s",alertstate="firing"}' % ALERT) is None, 60)
    def fwd_has(text):
        if not os.path.exists(fwd_log):
            return None
        return text in open(fwd_log, encoding="utf-8").read()

    resolved = wait_for(lambda: fwd_has("告警恢复"), 90)
    if back and cleared:
        ok("C1 拉回来就恢复", "{} 秒内 up 回 1、告警消失；适配器收到恢复={}".format(
            int(ARGS.recover_wait), bool(resolved)))
    else:
        bad("C1 拉回来就恢复", "up 回 1={}、告警消失={}、恢复文案={}".format(
            bool(back), bool(cleared), bool(resolved)))

    # ---------- D1 反证：它响的是"人不在"，不是"人在喊" ----------
    before = prom_one('up{job="%s"}' % JOB)
    beat(ARGS.guard_port, age=300.0)
    # alarm 是瞬态：AM 的下一拍真心跳就把它翻回 ok，所以必须直连 /metrics 读，
    # 经 Prometheus（15 秒一轮）几乎必然错过——133 的 D1 就是这么偶发红的。
    alarm_seen = wait_for(lambda: guard_metric("yichen_watchdog_state", ("state", "alarm")) == 1, 20)
    after_up = prom_one('up{job="%s"}' % JOB)
    alarm_state = 1 if alarm_seen else guard_metric("yichen_watchdog_state", ("state", "alarm"))
    wrong_rule = prom_one('ALERTS{alertname="%s",alertstate="firing"}' % ALERT)
    if after_up == 1 and alarm_state == 1 and not wrong_rule:
        ok("D1 它响的是「人不在」，不是「人在喊」",
           "guard 正判 alarm（灌了一条 300 秒前的心跳）而 up 仍是 {}、{} 不响——"
           "拿 state{{alarm}} 做规则就会在它替你喊的时候再喊一次".format(int(after_up), ALERT))
    else:
        bad("D1 它响的是「人不在」，不是「人在喊」",
            "up={}（原 {}）、state{{alarm}}={}、规则 firing={}".format(
                after_up, before, alarm_state, wrong_rule))

    # ---------- D2 反证：时钟跑快时判据不能哑 ----------
    # 用一个独立实例：:9101 那头 AM 还在推真心跳（每一拍都把评估时刻换成本机时间），
    # 会把这里灌的未来时刻顶掉，判成偶发。独立实例上没有别的写入者，结论是确定的。
    clock_port = ARGS.clock_port
    require_free(clock_port, "时钟反证实例")
    clock_proc = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "watchdog-guard.py"),
         "--port", str(clock_port), "--bind", "127.0.0.1",
         "--forward", "http://127.0.0.1:{}/alert".format(ARGS.fwd_port),
         "--grace", "3", "--interval", "1", "--max-gap", "20",
         "--clock-slack", "99999" if ARGS.blind_clock else "5"],
        stdout=open(clock_log, "a"), stderr=subprocess.STDOUT)
    PROCS.append(clock_proc)
    wait_for(lambda: http("GET", "http://127.0.0.1:{}/status".format(clock_port), timeout=2)[0] == 200, 20)

    def clock_state(name):
        code, body = http("GET", "http://127.0.0.1:{}/metrics".format(clock_port), timeout=5)
        return None if code != 200 else guard_metric_from(body, "yichen_watchdog_state", ("state", name))

    def clock_note():
        code, body = http("GET", "http://127.0.0.1:{}/status".format(clock_port), timeout=5)
        if code != 200:
            return ""
        try:
            return json.loads(body).get("note") or ""
        except ValueError:
            return ""

    beat(clock_port, age=-60.0)               # 评估时刻在未来 60 秒
    fut = wait_for(lambda: clock_state("alarm") == 1, 20)
    note = clock_note()
    beat(clock_port, age=5.0)                 # 灌回正常：负 gap 不是终态
    back = wait_for(lambda: clock_state("ok") == 1, 20)
    try:
        clock_proc.kill()
    except OSError:
        pass
    wait_port_released(clock_port)

    # ---------- D3 反证：校准源停掉时它不能装正常 ----------
    # 校准源就是它要保护的那个 Prometheus：拿它当尺子，就得能在它停掉时说出"我不知道
    # 两台机器差多少"。这里用独立实例（不同端口、不同 stale 阈值），并且用 try/finally
    # 保证一定 unpause——否则后面所有步骤都会看到一台被冻住的 Prometheus。
    require_free(clock_port, "校准反证实例")
    cal_args = [sys.executable, os.path.join(SCRIPTS, "watchdog-guard.py"),
                "--port", str(clock_port), "--bind", "127.0.0.1",
                "--forward", "http://127.0.0.1:{}/alert".format(ARGS.fwd_port),
                "--prom", ARGS.prom, "--grace", "3", "--interval", "1", "--max-gap", "120",
                "--calibrate-interval", "2", "--calibrate-stale", "15"]
    if ARGS.blind_calibrate:
        cal_args.append("--blind-calibrate")
    cal_proc = subprocess.Popen(
        cal_args,
        stdout=open(clock_log, "a"), stderr=subprocess.STDOUT)
    PROCS.append(cal_proc)
    wait_for(lambda: http("GET", "http://127.0.0.1:{}/status".format(clock_port), timeout=2)[0] == 200, 20)

    def cal_age():
        code, body = http("GET", "http://127.0.0.1:{}/metrics".format(clock_port), timeout=5)
        return None if code != 200 else guard_metric_from(body, "yichen_watchdog_calibrated_age_seconds")

    def calibrated_ok():
        age = cal_age()
        return age is not None and age == age      # NaN != NaN：没校准过就是 NaN

    calibrated = wait_for(calibrated_ok, 15)
    beat(clock_port, age=5.0)
    ok_before = wait_for(lambda: clock_state("ok") == 1, 20)
    paused = False
    try:
        sh("docker pause {}".format(ARGS.prom_container))
        paused = True
        gone = wait_for(lambda: clock_state("alarm") == 1, 40)
        note3 = clock_note()
        age3 = cal_age()
    finally:
        if paused:
            sh("docker unpause {}".format(ARGS.prom_container))
    try:
        cal_proc.kill()
    except OSError:
        pass
    wait_port_released(clock_port)

    if calibrated and ok_before and gone and "校准" in note3:
        ok("D3 校准源停掉时它不能装正常",
           "Prometheus pause 期间判 alarm，note：{}（校准年龄 {:.0f} 秒）".format(note3, age3 or -1))
    else:
        bad("D3 校准源停掉时它不能装正常",
            "校准年龄读数={}、pause 前 ok={}、pause 后 alarm={}，note：{}——"
            "尺子被冻住时它还在用旧值判，就没人知道判据已经不准了".format(
                calibrated is not None, bool(ok_before), bool(gone), note3 or "读不到"))

    if fut and "未来" in note and back:
        ok("D2 时钟跑快时判据不能哑",
           "灌了一条「评估时刻在未来 60 秒」的心跳，判 alarm；note：{}；灌回正常心跳后回 ok".format(note))
    else:
        bad("D2 时钟跑快时判据不能哑",
            "未来时刻的心跳没让它 alarm（state{{alarm}}=1 有={}），note：{}，灌回后回 ok={}——"
            "gap 是减法，负数时上限判据永远不触发".format(bool(fut), note or "读不到", bool(back)))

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
        if ARGS is not None and ARGS.yes:
            leave_guard("/tmp/yichen-guard-liveness-guard.log")


if __name__ == "__main__":
    sys.exit(guarded())
