#!/usr/bin/env python3
"""账本自己哑了，谁去喊人——150：告警原文的落盘口原来不在任何人的账上。

`alert-sink.py`（:9099）是 catch-all 路由 `local-sink` 的落点：AM 收到的每条告警都会
在这里落一行。群里消息会被刷掉，账本不会——它是事后追溯的唯一出处。

可它一直不在任何人的账上：`prometheus.yml` 不抓它、没有一条规则看它，136 的
`chain-coverage.yml` 把它列在 `unscraped` 里，理由是"它死了还能靠群消息看见故障本身"。
这条理由把两件事混了：群里看得见的是**故障**，看不见的是**账本死了**——恰恰因为它一死
群里一切正常，所以才没人会注意。

六项：
  A0 自己起的 sink 起来了，灌一条真落盘（账本多一行、records_total +1）
  A1 Prometheus 抓到了它（up{job="alert-sink"} == 1）
  A2 旧账先消掉（9099 平时没人跑，YichenAlertSinkDown 此刻可能已经在响）
  B1 反证：活着、正常收发的 150 秒里，两条规则都不响
  B2 杀掉它：up=0 → for 1m → firing → AM → 群里有增量
  C1 起回来就不响了
  D1 能收不能写：重启一个新的 sink，把文件改 400、目录改 500 → 灌 3 条全是 500、
     requests 涨而 records 不动、write_errors 上走 → 权限还回去后又恢复记账
     → YichenAlertSinkWriteFailing 进 firing、AM 收到、群里收到

D1 是本轮的核心：它是唯一能证明"进程活着、端口通、账本却是空的"这件事有信号的一项。
D1 里只有写失败、随后 records 又恢复增长，所以 `YichenAlertSinkStale`（要 10 分钟窗口内
有请求零记录）在那几秒里根本不成立——能在这个时间尺度上响的只有 `YichenAlertSinkWriteFailing`
（increase[10m] > 0、for 1m），D1 顺带把它端到端验了：firing → AM → 群。
Stale 与 WriteFailing 的**恢复**都交 promtool（第 35 / 36 组）：前者的窗口内成功记录还在
（counter reset 会被 increase 并入），后者要等 10 分钟窗口滚过去，端到端等到期不值得。
`--blind-write` 是 D1 的反证：跳过只读改造，写成功了，D1 必须红。

用法：
    python3 scripts/verify-alert-sink-liveness.py
    python3 scripts/verify-alert-sink-liveness.py --blind-write   # 反证：D1 该红

需要：Prometheus 9090（已加载 job alert-sink）、Alertmanager 9093、
宿主机 9099 / 9100 / 9113 空闲。**会真 kill 一次自己起的 sink 再拉起来**，
只 kill 自己 Popen 出来的 pid，不动任何别人的容器与进程（137 的规矩）。
"""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import sink_guard

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")

DOWN = "YichenAlertSinkDown"
STALE = "YichenAlertSinkStale"
WRITE_FAIL = "YichenAlertSinkWriteFailing"
JOB = "alert-sink"
MARK = "告警账本没了"
MARK_WRITE = "写不进盘"
OUT = "/tmp/yichen-sink-liveness.jsonl"
OUT_D1 = "/tmp/yichen-sink-liveness-d1/yichen-alerts.jsonl"
DIR_D1 = os.path.dirname(OUT_D1)

ARGS = None
BOT = None
results = []
PROCS = []


def ok(name, detail=""):
    print("[PASS] {} — {}".format(name, detail) if detail else "[PASS] " + name, flush=True)
    results.append((True, name, detail))


def bad(name, detail=""):
    print("[FAIL] {} — {}".format(name, detail) if detail else "[FAIL] " + name, flush=True)
    results.append((False, name, detail))


def info(text):
    print("[INFO] {}".format(text), flush=True)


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


def wait_for(fn, timeout, step=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(step)
    return None


def prom(expr):
    q = urllib.parse.urlencode({"query": expr})
    code, body = http("GET", "{}/api/v1/query?{}".format(ARGS.prom, q))
    if code != 200:
        return None
    try:
        return json.loads(body)["data"]["result"]
    except (KeyError, ValueError):
        return None


def firing(alert):
    """这条规则现在是不是真的在 firing。

    `ALERTS{alertname="X"}` 在 pending 时也有一条（for 还没满足），只数条数会把
    pending 当"响了"——149 实测 kill 后 10 秒就是 pending、70 秒才进 AM。
    """
    return bool(prom('ALERTS{{alertname="{}", alertstate="firing"}}'.format(alert)))


def prom_one(expr):
    got = prom(expr)
    if not got:
        return None
    try:
        return float(got[0]["value"][1])
    except (KeyError, IndexError, ValueError):
        return None


def prom_rule_errors():
    """所有规则里写不进去的那些（`health=err` + `lastError`）。

    150 第一次跑就撞上了：Docker 虚拟盘写满（`/dev/vda1 100%`），Prometheus 的
    `write to WAL` 全部失败。规则**照样 firing**（`/api/v1/rules` 里 state=firing），
    但 `ALERTS` 这条序列写不进 WAL —— 于是 `ALERTS{alertname="X"}` 变成空集。
    所有"等到 firing 才判过"的判据都会把 firing 读成"没响"，A2 那种
    `not firing(...)` 更是恒真——整套脚本会**静默假绿**。

    这不是被测组件的问题，是先决条件坏了。必须先证明 Prometheus 自己写得进盘，
    后面的判据才有意义。
    """
    code, body = http("GET", "{}/api/v1/rules?type=alert".format(ARGS.prom))
    if code != 200:
        return None
    try:
        data = json.loads(body)["data"]["groups"]
    except (KeyError, ValueError):
        return None
    return [(r["name"], r.get("lastError") or "?") for g in data for r in g["rules"]
            if r.get("lastError")]


def am_count(alert):
    q = urllib.parse.urlencode({"filter": 'alertname="{}"'.format(alert)})
    code, body = http("GET", "{}/api/v2/alerts?{}".format(ARGS.am, q))
    if code != 200:
        return None
    try:
        alerts = json.loads(body)
    except ValueError:
        return None
    return len([a for a in alerts if (a.get("status") or {}).get("state") == "active"])


def metrics():
    code, body = http("GET", "http://127.0.0.1:{}/metrics".format(ARGS.port), timeout=5)
    if code != 200:
        return None
    out = {}
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) == 2:
            try:
                out[parts[0]] = float(parts[1])
            except ValueError:
                pass
    return out


class FakeBot(object):
    """群机器人的落点：适配器把文案翻成飞书结构 POST 到这里。"""

    def __init__(self, port):
        self.port = port
        self.bodies = []
        self.lock = threading.Lock()
        self.server = None

    def serve(self):
        bot = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8", "replace")
                with bot.lock:
                    bot.bodies.append(body)
                raw = json.dumps({"code": 0, "msg": "success"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def hits(self, needle):
        with self.lock:
            return sum(1 for b in self.bodies if needle in b)

    def stop(self):
        if self.server:
            self.server.shutdown()


def start_sink(logfile, out=OUT, guard=True):
    """起一个接收端。`guard=True` 时起完就地自证一条（尺子不响后面数什么都不算）。

    D1 那一次给 `guard=False`。那条用例的前提是「新账本、计数从零起」，哨兵会把它
    打破（实测 Δrequests 3 → 7）。当前判据用增量扣掉，接了也能 8/8——所以这里是
    **留白不是修 bug**：一旦将来给 D1 加「窗口内零增长」这类判据，接了就会红。
    """
    proc = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "alert-sink.py"),
         "--port", str(ARGS.port), "--out", out],
        stdout=open(logfile, "a"), stderr=subprocess.STDOUT)
    PROCS.append(proc)
    if guard:
        # 先等它真的 listen（Popen 返回时还没 bind），再推哨兵；否则尺子会报
        # 「端口没起」——那不是被测组件的错。
        deadline = time.time() + 20
        while time.time() < deadline:
            if proc.poll() is not None:
                raise SystemExit("尺子自证失败：接收端起不来（pid {} 已退出），看 {}".format(
                    proc.pid, logfile))
            try:
                with urllib.request.urlopen(
                        "http://127.0.0.1:{}/".format(ARGS.port), timeout=1) as resp:
                    info = json.loads(resp.read().decode("utf-8"))
                if info.get("pid") == proc.pid:
                    break
            except Exception:  # noqa: BLE001  拒连/超时都算"还没起"
                pass
            time.sleep(0.25)
        sink_guard.ensure(ARGS.port, out=out, proc=proc, log_hint=str(logfile))
    return proc


def probe_payload(name="YichenSinkProbe", status="firing"):
    return {"version": "4", "status": status, "alerts": [{
        "status": status,
        "labels": {"alertname": name, "severity": "warning",
                   "application": "yichen-monitoring"},
        "annotations": {"summary": "sink 存活探针"},
        "startsAt": "2026-12-26T00:00:00Z",
    }]}


def push(times=1):
    """往 sink 灌一条真载荷，返回最后一次的 HTTP 状态码。"""
    code = None
    for _ in range(times):
        code, _ = http("POST", "http://127.0.0.1:{}/alert?channel=dingtalk".format(ARGS.port),
                       probe_payload())
    return code


def stop_sink(proc):
    """停掉自己 Popen 的 sink，并等到端口真空出来。

    150 第一次跑 D1 时这里错了：只 terminate + wait(5)，超时抛异常后被 except 吞掉，
    旧 sink 还占着 9099，新起的那个 bind 失败立刻退出——`/metrics` 读到的是**旧进程**
    的计数（requests=2、records=2），D1 判成"新 sink 起不来"。
    """
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=8)
    except Exception as exc:  # noqa: BLE001
        info("停 sink 报错（继续等端口）：{}".format(exc))
    for _ in range(20):
        with socket.socket() as sock:
            sock.settimeout(0.5)
            if sock.connect_ex(("127.0.0.1", ARGS.port)) != 0:
                return True
        time.sleep(0.5)
    return False


def stop_all():
    for proc in PROCS:
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass


def main():
    global ARGS, BOT
    parser = argparse.ArgumentParser()
    parser.add_argument("--prom", default=os.environ.get("PROM", "http://127.0.0.1:9090"))
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--port", type=int, default=9099)
    parser.add_argument("--fwd-port", type=int, default=9100)
    parser.add_argument("--bot-port", type=int, default=9113)
    parser.add_argument("--quiet-wait", type=float, default=150.0,
                        help="B1 反证等多久（> scrape 15 + for 60/120）")
    parser.add_argument("--alert-wait", type=float, default=120.0,
                        help="B2 等规则进 firing 多久")
    parser.add_argument("--blind-write", action="store_true",
                        help="反证：D1 不改只读，看 D1 会不会红")
    ARGS = parser.parse_args()

    sink_log = "/tmp/yichen-sink-liveness.log"
    fwd_log = "/tmp/yichen-sink-liveness-fwd.log"
    for path in (sink_log, fwd_log, OUT):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    shutil.rmtree(DIR_D1, ignore_errors=True)
    os.makedirs(DIR_D1, exist_ok=True)

    print("=" * 78)
    print("账本自己哑了，谁去喊人")
    print("=" * 78)

    require_free(ARGS.port, "alert-sink")
    require_free(ARGS.fwd_port, "群适配器")
    require_free(ARGS.bot_port, "假机器人")

    BOT = FakeBot(ARGS.bot_port)
    BOT.serve()
    info("假机器人起来了：127.0.0.1:{}".format(ARGS.bot_port))

    fwd = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "alert-forward.py"),
         "--port", str(ARGS.fwd_port),
         "--feishu", "http://127.0.0.1:{}/feishu".format(ARGS.bot_port),
         "--dingtalk", "http://127.0.0.1:{}/dingtalk".format(ARGS.bot_port)],
        stdout=open(fwd_log, "w"), stderr=subprocess.STDOUT)
    PROCS.append(fwd)

    sink = start_sink(sink_log)

    # ---------- A0 起来了，而且真记下了 ----------
    snap = wait_for(lambda: metrics() if metrics() else None, 25)
    if not snap:
        bad("A0 sink 起来了", "25 秒内 /metrics 读不出来，看 {}".format(sink_log))
        return finish()
    # 只能用增量：此刻 AM 那边正在往 :9099 发别的告警（catch-all 路由，业务服务没起时
    # 一堆 YichenServiceDown 在响），账本与 records_total 本来就在涨。
    rec0 = snap.get("yichen_alert_sink_records_total", 0)
    code = push(1)
    grown = wait_for(
        lambda: (metrics() or {}).get("yichen_alert_sink_records_total", 0) - rec0 >= 1, 15)
    lines = 0
    try:
        with open(OUT, encoding="utf-8") as fp:
            lines = len([ln for ln in fp if ln.strip()])
    except OSError:
        pass
    if code == 200 and grown and lines >= 1:
        ok("A0 sink 起来了，而且真记下了",
           "POST 200 → 账本 {} 行、records_total 从 {:.0f} 涨到 {:.0f}、/metrics 读得出四个数".format(
               lines, rec0, (metrics() or {}).get("yichen_alert_sink_records_total", 0)))
    else:
        bad("A0 sink 起来了，而且真记下了",
            "POST={}、records_total 涨没涨={}（基线 {:.0f}）、账本 {} 行（日志 {}）".format(
                code, grown, rec0, lines, sink_log))
        return finish()

    # ---------- A1 Prometheus 抓到了 ----------
    up = wait_for(lambda: prom_one('up{job="%s"}' % JOB), 40)
    if up == 1:
        ok("A1 Prometheus 抓到了账本", 'up{job="alert-sink"} == 1')
    else:
        bad("A1 Prometheus 抓到了账本",
            "40 秒内 up != 1（拿到 {}）——prometheus.yml 里没有这个 job，"
            "或者抓的不是 :{}".format(up, ARGS.port))
        return finish()

    # ---------- A1.5 先证明 Prometheus 自己写得进盘 ----------
    errs = prom_rule_errors()
    if errs is None:
        bad("A1.5 Prometheus 规则评估健康", "读不到 /api/v1/rules，无法确认先决条件")
        return finish()
    if errs:
        bad("A1.5 Prometheus 规则评估健康",
            "{} 条规则的 lastError 非空（如 {}：{}）——Prometheus 写不进 WAL 时 ALERTS 序列"
            "会是空的，后面所有「等到 firing」的判据都会静默假绿。先修环境（Docker 盘满不算"
            "被测组件的问题）".format(len(errs), errs[0][0], errs[0][1][:60]))
        return finish()
    ok("A1.5 Prometheus 规则评估健康",
       "所有规则 lastError 为空——ALERTS 序列写得进去，后面的判据才有意义")

    # ---------- A2 先把旧账消掉 ----------
    # 9099 平时没人跑，YichenAlertSinkDown 本机长期在响。不先等它恢复，
    # B1/B2 分不清"响"是因为这次 kill 还是因为进程本来就一直没起。
    info("A2 等这条告警自己恢复（up=1 起算 for 1 分钟）")
    quiet = wait_for(lambda: (not firing(DOWN) and not am_count(DOWN)), 130)
    if quiet:
        ok("A2 旧账先消掉", "起来了 1 分钟以上，规则自己 resolved，AM 里也空了")
    else:
        bad("A2 旧账先消掉",
            "130 秒内没消失（firing={}、AM={} 条）——后面的反证就不成立（日志 {}）".format(
                firing(DOWN), am_count(DOWN), sink_log))
        return finish()

    # ---------- B1 反证：活着、正常收发时不响 ----------
    def bot_settled(quiet_seconds=30.0):
        last, last_at = BOT.hits(MARK), time.time()
        deadline = time.time() + quiet_seconds + 40
        while time.time() < deadline:
            time.sleep(5)
            cur = BOT.hits(MARK)
            if cur != last:
                last, last_at = cur, time.time()
            elif time.time() - last_at >= quiet_seconds:
                return cur
        return BOT.hits(MARK)

    base_bot = bot_settled()
    info("群里安静下来了，基线 {} 条".format(base_bot))
    info("B1 反证：先等 {:.0f} 秒不杀它，中途再灌一条".format(ARGS.quiet_wait))
    time.sleep(ARGS.quiet_wait / 2)
    push(1)
    time.sleep(ARGS.quiet_wait / 2)
    quiet_down = firing(DOWN)
    quiet_stale = firing(STALE)
    quiet_write = firing(WRITE_FAIL)
    quiet_bot = BOT.hits(MARK) - base_bot
    if not quiet_down and not quiet_stale and not quiet_write and quiet_bot == 0:
        ok("B1 反证：活着且正常收发时三条规则都不响",
           "{:.0f} 秒里 Down={}、Stale={}、WriteFailing={}、群里 0 条——Stale 判的是"
           "「在收但没记下」、WriteFailing 判的是「写失败过」，都不是「最近没记录」"
           "（静默期的反例见 promtool 用例）".format(
               ARGS.quiet_wait, quiet_down, quiet_stale, quiet_write))
    else:
        bad("B1 反证：活着且正常收发时三条规则都不响",
            "Down={}、Stale={}、WriteFailing={}、群里 {} 条——进程明明好好在记，"
            "规则却响了（日志 {}）".format(
                quiet_down, quiet_stale, quiet_write, quiet_bot, sink_log))

    # ---------- B2 杀掉它，看谁喊 ----------
    info("B2 杀掉自己起的 sink（pid {}）".format(sink.pid))
    try:
        sink.kill()
        sink.wait(timeout=10)
    except Exception as exc:  # noqa: BLE001
        info("kill 报错（继续看结果）：{}".format(exc))

    down = wait_for(lambda: prom_one('up{job="%s"}' % JOB) == 0, 45)
    fired = wait_for(lambda: firing(DOWN), ARGS.alert_wait)
    in_am = wait_for(lambda: (am_count(DOWN) or None), 110)
    in_bot = wait_for(lambda: (BOT.hits(MARK) - base_bot) or None, 60)

    if down and fired and in_am and in_bot:
        ok("B2 它死了，群里有人喊",
           "up 变 0 → ALERTS 进 firing → AM 里 {} 条 → 群里真收到 {} 条带「{}」的消息".format(
               in_am, in_bot, MARK))
    else:
        bad("B2 它死了，群里有人喊",
            "up==0={}、firing={}、AM={} 条、群里={} 条——账本静悄悄停了，"
            "群里一切正常（日志 {} / {}）".format(
                down, fired, in_am, in_bot, sink_log, fwd_log))

    # ---------- C1 拉回来 ----------
    start_sink(sink_log)
    back = wait_for(lambda: prom_one('up{job="%s"}' % JOB) == 1, 60)
    cleared = wait_for(lambda: not firing(DOWN), 110)
    if back == 1 and cleared:
        ok("C1 拉回来就不响了", "up 回 1，规则的 ALERTS 也消了")
    else:
        bad("C1 拉回来就不响了",
            "up 回 1={}、告警消失={}（日志 {}）".format(back, cleared, sink_log))

    # ---------- D1 能收不能写 ----------
    # 这里必须是一个**计数从零开始**的 sink：Stale 判的是"10 分钟内有请求但零记录"，
    # 前面 A0/B1 的成功记录会让 records_total 在窗口内涨过，规则不可能成立。
    # 重启换新账本文件，records 从 0 起且一直不涨，窗口才是干净的。
    info("D1 重启一个全零计数的 sink（新账本 {}）".format(OUT_D1))
    # 先停掉 C1 起回来的那个（只停自己 Popen 的 pid，不按端口、不 pkill）
    running = [proc for proc in PROCS
               if proc.poll() is None and proc.args and "alert-sink.py" in " ".join(proc.args)]
    if not running or not stop_sink(running[-1]):
        bad("D1 能收不能写", "停不掉 C1 起的 sink（:{} 仍被占）—".format(ARGS.port))
        return finish()
    d1_sink = start_sink(sink_log, out=OUT_D1, guard=False)
    got = wait_for(lambda: metrics() if metrics() else None, 25)
    if not got:
        bad("D1 能收不能写", "新的 sink 25 秒内 /metrics 读不出来（日志 {}）".format(sink_log))
        return finish()
    # 基线：AM 那边可能正有一条刚到（C1 的 resolved 通知也落这里），所以不能要求"计数是零"，
    # 只能取基线比增量。
    req0 = got.get("yichen_alert_sink_requests_total", 0)
    rec0 = got.get("yichen_alert_sink_records_total", 0)
    err0 = got.get("yichen_alert_sink_write_errors_total", 0)
    info("D1 基线 requests={:.0f} records={:.0f} writeErrors={:.0f}".format(req0, rec0, err0))

    if ARGS.blind_write:
        info("D1 被 --blind-write 关掉：不改只读，直接灌")
    else:
        # 两处都要动，缺一不可：
        # ① 目录 500 —— 文件被删/被清之后再也创建不出来（/tmp 被清就是这个形态）
        # ② 文件 400 —— 文件还在但写不进去（磁盘满、权限被改是这个形态）
        # 只改目录不够：sink 启动时已经 open(...,"a") 把文件建出来了，
        # 目录不可写并不妨碍往已存在的文件里写。
        os.chmod(OUT_D1, 0o400)
        os.chmod(DIR_D1, 0o500)
        info("D1 改只读：{}（400）+ 目录（500）".format(OUT_D1))
    codes = []
    for _ in range(3):
        codes.append(push(1))
        time.sleep(1)
    time.sleep(2)
    after = metrics() or {}
    d_req = after.get("yichen_alert_sink_requests_total", 0) - req0
    d_rec = after.get("yichen_alert_sink_records_total", 0) - rec0
    d_err = after.get("yichen_alert_sink_write_errors_total", 0) - err0
    info("D1 灌了 3 条：HTTP={}、Δrequests={:.0f}、Δrecords={:.0f}、ΔwriteErrors={:.0f}".format(
        codes, d_req, d_rec, d_err))

    # 收尾：把权限还回去，否则 /tmp 里留个 500 的目录
    try:
        os.chmod(DIR_D1, 0o700)
        os.chmod(OUT_D1, 0o644)
    except OSError:
        pass

    healed = push(1)
    healed_rec = wait_for(
        lambda: (metrics() or {}).get("yichen_alert_sink_records_total", 0) - rec0 > d_rec, 15)

    # 规则层：账本写不进去这件事，得有人喊。Stale 要等「10 分钟窗口内有请求、零记录」，
    # 而 D1 造的失败只持续几秒、之后 records 又恢复增长，Stale 判据根本不成立——
    # 只有 WriteFailing（increase[10m] > 0、for 1m）能在这个时间尺度上响。
    # 反证时（--blind-write）写成功了，没有 increase，这一步本来就不该响，跳过等待。
    wf_base = BOT.hits(MARK_WRITE)
    wf_firing = wf_am = wf_bot = None
    if not ARGS.blind_write:
        wf_firing = wait_for(lambda: firing(WRITE_FAIL), 150, step=5)
        wf_am = wait_for(lambda: (am_count(WRITE_FAIL) or None), 60)
        wf_bot = wait_for(lambda: (BOT.hits(MARK_WRITE) - wf_base) or None, 60)
    info("D1 规则层：firing={}、AM={}、群里={}".format(
        bool(wf_firing), wf_am or 0, wf_bot or 0))

    all_500 = all(c == 500 for c in codes)
    if (all_500 and d_req >= 3 and d_rec == 0 and d_err >= 3 and healed == 200 and healed_rec
            and wf_firing and wf_am and wf_bot):
        ok("D1 能收不能写：账本在收，一行都没记下",
           "3 条全 500、Δrequests={:.0f} 而 Δrecords=0、ΔwriteErrors={:.0f}；"
           "权限还回去后一条 200 且记账恢复；{} 进 firing、AM {} 条、群里 {} 条——"
           "判据看的是「收」与「记」两个数的关系，不是「进程在不在」".format(
               d_req, d_err, WRITE_FAIL, wf_am, wf_bot))
    else:
        bad("D1 能收不能写：账本在收，一行都没记下",
            "全 500={}（{}）、Δrequests={:.0f}、Δrecords={:.0f}、ΔwriteErrors={:.0f}、"
            "修好后 200={} 且恢复记账={}；规则 firing={}、AM={}、群里={}——"
            "写不进去却没人知道，账本会静静地空掉（日志 {}）".format(
                all_500, codes, d_req, d_rec, d_err, healed, healed_rec,
                bool(wf_firing), wf_am or 0, wf_bot or 0, sink_log))

    # Stale 不在这一项里验：它判的是"10 分钟窗口内有请求零记录"，前面 A0/B1 的成功记录
    # 还在窗口内（counter 的 reset 会被 increase 并入），端到端等窗口自然到期要 10 分钟，
    # CI 上不划算。它由 promtool 第 35 组用例证：请求在涨、记录不动 → firing；
    # 静默期与正常期两个反例都不响。
    # WriteFailing 的**恢复**同样不在这里等：它的判据带 10 分钟窗口，写失败之后
    # increase 要等窗口滚过去才回到 0。这条由 promtool 第 36 组的第三块证（失败过、
    # 之后不再涨 → 15 分钟时不再响）。D1 只证「响了、进 AM 了、群里收到了」。

    return finish()


def finish():
    passed = sum(1 for good, _, _ in results if good)
    print("-" * 78)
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
        if BOT is not None:
            BOT.stop()


if __name__ == "__main__":
    sys.exit(guarded())
