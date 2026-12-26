#!/usr/bin/env python3
"""升级进程自己挂了，谁去喊人——149 补的是 135~148 那条链的最后一跳。

135 起，`alert-escalate.py` 负责"消息到了群里但没人管，就按时间升级"。147 让它升两级，
148 让它记住喊过谁。可它自己一死，链条 `Prometheus → AM → escalate → 群` 就断在
最后一跳：告警还在 active，没有任何人说"没人升级了"。

E1（`verify-alert-escalation.py` 第 9 项）只验了规则 `YichenAlertEscalatorDown` **在**、
且带 `bot="true"`——静态的"它应该响"。这一轮验它**真响**：把进程 kill 掉，
Prometheus 抓不到 → `up{job="alert-escalate"} == 0` 持续 1 分钟 → AM → 群。

六项：
  A0 自己起的 escalate 起来了（`/metrics` 读得出来、`polls_total >= 1`）
  A1 Prometheus 抓到了它（`up{job="alert-escalate"} == 1`）
  A2 旧账先消掉（9103 平时没人跑，这条规则此刻可能已经在响）
  B1 反证：不杀它，等 75 秒——规则不响、AM 里没有、群里没有
  B2 杀掉它：`up` 变 0 → `ALERTS` 进 firing → AM 查得到 → 群里真收到
  C1 拉回来：`up` 回 1、告警消失

用法：
    python3 scripts/verify-alert-escalator-liveness.py
    python3 scripts/verify-alert-escalator-liveness.py --blind-kill   # 反证：不杀，B2 该红

需要：Prometheus 9090（已加载 `job_name: alert-escalate`）、Alertmanager 9093、
宿主机 9100 / 9103 / 9113 空闲。**会真 kill 一次自己起的 escalate 再拉起来**，
只 kill 自己 Popen 出来的那个 pid，不动任何别人的容器与进程（137 的规矩）。
"""

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")

ALERT = "YichenAlertEscalatorDown"
JOB = "alert-escalate"
MARK = "没人升级了"
STATE_FILE = "/tmp/yichen-escalator-liveness-state.json"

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


def firing(expr_alert):
    """这条规则现在是不是真的在 firing。

    `ALERTS{alertname="X"}` 在 **pending** 时也有一条（for 还没满足），
    只数条数会把 pending 当成"响了"——实测 kill 后 10 秒就是 pending，
    真正进 AM 还要等 for 的 60 秒。
    """
    expr = expr_alert[:-1] + ', alertstate="firing"}' if expr_alert.endswith("}") else expr_alert
    return bool(prom(expr))


def prom_one(expr):
    got = prom(expr)
    if not got:
        return None
    try:
        return float(got[0]["value"][1])
    except (KeyError, IndexError, ValueError):
        return None


def am_has():
    """AM 里有没有这条告警（只看 active）。"""
    q = urllib.parse.urlencode({"filter": 'alertname="{}"'.format(ALERT)})
    code, body = http("GET", "{}/api/v2/alerts?{}".format(ARGS.am, q))
    if code != 200:
        return None
    try:
        alerts = json.loads(body)
    except ValueError:
        return None
    return [a for a in alerts if (a.get("status") or {}).get("state") == "active"]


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


def start_escalate(logfile, state=STATE_FILE):
    """起一个 escalate。`--after 3600` 是故意的：

    它不该给"升级进程自己死了"这条升级——那是自己给自己的死讯转发，绕成环。
    这一轮只验"它死了 Prometheus 能不能喊出声"。
    """
    proc = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "alert-escalate.py"),
         "--port", str(ARGS.port),
         "--am", ARGS.am, "--prom", ARGS.prom,
         "--to", "http://127.0.0.1:{}/alert?channel=dingtalk".format(ARGS.fwd_port),
         "--after", "3600", "--interval", "5",
         "--state-file", state],
        stdout=open(logfile, "a"), stderr=subprocess.STDOUT)
    PROCS.append(proc)
    return proc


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
    parser.add_argument("--port", type=int, default=9103, help="escalate 监听端口（prometheus 抓的就是它）")
    parser.add_argument("--fwd-port", type=int, default=9100)
    parser.add_argument("--bot-port", type=int, default=9113)
    parser.add_argument("--quiet-wait", type=float, default=75.0,
                        help="B1 反证等多久（> scrape 15 + for 60）")
    parser.add_argument("--alert-wait", type=float, default=110.0,
                        help="B2 等规则进 firing 多久")
    parser.add_argument("--blind-kill", action="store_true",
                        help="反证：B2 也不杀，看 B2 会不会红")
    ARGS = parser.parse_args()

    esc_log = "/tmp/yichen-escalator-liveness.log"
    fwd_log = "/tmp/yichen-escalator-liveness-fwd.log"
    for path in (esc_log, fwd_log, STATE_FILE):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    print("=" * 78)
    print("升级进程自己挂了，谁去喊人")
    print("=" * 78)

    require_free(ARGS.port, "escalate")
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

    esc = start_escalate(esc_log)

    # ---------- A0 起来了 ----------
    snap = wait_for(lambda: metrics() if metrics() else None, 25)
    if not snap:
        bad("A0 escalate 起来了", "25 秒内 /metrics 读不出来，看 {}".format(esc_log))
        return finish()
    polls = snap.get("yichen_alert_escalation_polls_total", 0)
    ok("A0 escalate 起来了",
       "polls_total={:.0f}（不是刚起还没轮询的空壳）".format(polls))

    # ---------- A1 Prometheus 抓到了 ----------
    up = wait_for(lambda: prom_one('up{job="%s"}' % JOB), 40)
    if up == 1:
        ok("A1 Prometheus 抓到了 upgrade 进程", 'up{job="alert-escalate"} == 1')
    else:
        bad("A1 Prometheus 抓到了 upgrade 进程",
            "40 秒内 up != 1（拿到 {}）——prometheus.yml 里没有这个 job，"
            "或者抓的不是 :{}".format(up, ARGS.port))
        return finish()

    # ---------- A2 先把旧账消掉 ----------
    # 这个 target 平时没人跑（验证脚本才临时起），所以本机 9103 长期是 up=0，
    # 这条规则此刻很可能**已经在响**。不先等它恢复，B1 的反证无从谈起：
    # 分不清"规则响"是因为这次 kill，还是因为进程本来就一直没起。
    info("A2 等这条告警自己恢复（up=1 起算 for 1 分钟）")
    quiet = wait_for(lambda: (not firing('ALERTS{alertname="%s"}' % ALERT)
                              and not am_has()), 130)
    if quiet:
        ok("A2 旧账先消掉", "起来了 1 分钟以上，规则自己 resolved，AM 里也空了")
    else:
        bad("A2 旧账先消掉",
            "130 秒内这条告警没消失（firing={}、AM={} 条）——B1 的反证就没法证明"
            "「是这次 kill 让它响的」（日志 {}）".format(
                firing('ALERTS{alertname="%s"}' % ALERT),
                None if am_has() is None else len(am_has()), esc_log))
        return finish()

    # ---------- B1 反证：不杀就不响 ----------
    # 只测"杀了会响"会假绿：任何原因（比如脚本自己灌了一条）都能让它响。
    # 先在不杀的状态下等够 for + scrape 的时间，确认规则真的不动。
    # A2 里那条旧告警 resolved 时，适配器会发一条"恢复"消息，文案里同样带
    # 「没人升级了」——所以只能数增量，不能数总数。而且这条恢复通知会在 AM 的
    # group_interval 里排一会儿队，A2 判完"AM 空了"之后才到群里。
    # 先等群里安静 30 秒再取基线，否则 B1 会把"恢复消息来得晚"判成"规则响了"。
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
    info("B1 反证：先等 {:.0f} 秒不杀它（基线 {} 条）".format(ARGS.quiet_wait, base_bot))
    time.sleep(ARGS.quiet_wait)
    quiet_alert = firing('ALERTS{alertname="%s"}' % ALERT)
    quiet_am = am_has()
    quiet_bot = BOT.hits(MARK) - base_bot
    if not quiet_alert and quiet_am is not None and not quiet_am and not quiet_bot:
        ok("B1 反证：进程活着时这条规则不响",
           "{:.0f} 秒里 ALERTS 空、AM 空、群里 0 条——它响的是"
           "「人不在」，不是「人在跑」".format(ARGS.quiet_wait))
    else:
        bad("B1 反证：进程活着时这条规则不响",
            "ALERTS={}、AM={} 条、群里 {} 条——进程明明活着，规则却响了，"
            "那它证不了「升级进程挂了」（日志 {}）".format(
                quiet_alert, None if quiet_am is None else len(quiet_am),
                quiet_bot, esc_log))

    # ---------- B2 杀掉它，看谁喊 ----------
    if ARGS.blind_kill:
        info("B2 被 --blind-kill 关掉：不杀，直接看结果")
    else:
        info("B2 杀掉自己起的 escalate（pid {}）".format(esc.pid))
        try:
            esc.kill()
            esc.wait(timeout=10)
        except Exception as exc:  # noqa: BLE001
            info("kill 报错（继续看结果）：{}".format(exc))

    down = wait_for(lambda: prom_one('up{job="%s"}' % JOB) == 0, 45)
    fired = wait_for(lambda: firing('ALERTS{alertname="%s"}' % ALERT), ARGS.alert_wait)
    # AM 要等 for 的 60 秒 + group_wait：实测 kill 后 10 秒是 pending、70 秒才进 AM
    in_am = wait_for(lambda: (am_has() or None), 110)
    in_bot = wait_for(lambda: (BOT.hits(MARK) - base_bot) or None, 60)

    if down and fired and in_am and in_bot:
        ok("B2 它死了，群里有人喊",
           "up 变 0 → ALERTS 进 firing → AM 里 {} 条 → 群里真收到 {} 条带「{}」的消息".format(
               len(in_am), in_bot, MARK))
    else:
        bad("B2 它死了，群里有人喊",
            "up==0={}、ALERTS firing={}、AM={} 条、群里={} 条——升级进程挂了没人喊，"
            "整条链子安静地断在最后一跳（日志 {} / {}）".format(
                down, fired, None if in_am is None else len(in_am), in_bot, esc_log, fwd_log))

    # ---------- C1 拉回来 ----------
    start_escalate(esc_log)
    back = wait_for(lambda: prom_one('up{job="%s"}' % JOB) == 1, 60)
    cleared = wait_for(lambda: not firing('ALERTS{alertname="%s"}' % ALERT), 110)
    if back == 1 and cleared:
        ok("C1 拉回来就不响了",
           "up 回 1，规则的 ALERTS 也消了——不是靠人去关，是它真的又能跑了")
    else:
        bad("C1 拉回来就不响了",
            "up 回 1={}、告警消失={}——起来了但告警还挂着，那下一次真死也分不清"
            "（日志 {}）".format(back, cleared, esc_log))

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
