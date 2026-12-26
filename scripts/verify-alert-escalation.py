#!/usr/bin/env python3
"""消息到了群里，但没人管——135 的九项。

134 证明消息真到了群。可"到了群"和"有人处理"之间还隔着一层：repeat_interval 只把
同一页再推给同一批人，推一百次也不会变成"另一个人来看一眼"。

群机器人没有 ack，问不到"有没有人看"，所以只能按**时间**升级：一条告警持续超过
阈值还没恢复，就换一个出口、换一套话说一遍。三条规矩：按时间不按次数、
同一 fingerprint 只升级一次、恢复后清账（再响是新的故障，应该能再升级一次）。

九项：
  A1 `/metrics` 三项指标在（tracked / sent_total / oldest_seconds）
  A2 Prometheus 抓到了升级进程（`up{job="alert-escalate"} == 1`）
  B1 打一条 11 分钟前开始的告警 → 30 秒内升级消息到出口（带【升级】与原实例名）
  B2 再等两轮 → 同一条不再升级（只升级一次）
  C1 给它一个短的 endsAt 让它自己到点 → 连续几轮没见到就清账
     （AM 不接受把 active 改回 resolved，过去的 endsAt 会被忽略，见文件内注释）
  C2 等它真从 /api/v2/alerts 消失后再响一次 → 又升级一次（清账生效）
  D1 反证：2 分钟前开始的告警不升级（阈值没到）
  E1 规则 YichenAlertEscalatorDown 在且 bot="true"
  F1 反证：心跳类告警不升级（探针不是故障；故意用 severity=critical，
     这样唯一能挡住它的就是"按名字排除"，不会被严重度顺手挡住）
  D2 升级的 10 分钟是两台机器的 10 分钟（钟差进判据）
  D3 起算点是「故障开始」，不是「for 满足」（规则的 for 加回去）
  D4 喊了一次还是没人管 → 第二级换一套话再喊（`--after2`；反证只喊一级）
  D5 记账跨重启（`--state-file`）：重启后不许把已经喊过的再喊一遍

用法：
    python3 scripts/verify-alert-escalation.py

需要：Alertmanager 9093、Prometheus 9090（已加载 job_name: alert-escalate）、
宿主机 9100 / 9103 / 9105 / 9113 空闲。只起停自己拉起的进程，不动任何别人的容器。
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
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")

JOB = "alert-escalate"
RULE = "YichenAlertEscalatorDown"
MARK = "【升级】"

ARGS = None
BOT = None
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


def require_free(port, label=""):
    """端口被占就红，绝不 kill。理由见 docs/design/port-guard.md。

    以前这里是 `lsof … | xargs kill -9`：本机跑这个脚本时会把真开着的
    alert-forward / alert-escalate 一起打掉，日志里一个字都不提杀了谁。
    """
    with socket.socket() as sock:
        sock.settimeout(0.4)
        if sock.connect_ex(("127.0.0.1", port)) == 0:
            raise SystemExit(
                "端口 {}（{}）被占用，先看是谁再决定：\n"
                "  lsof -nP -iTCP:{} -sTCP:LISTEN\n"
                "确认那是上一轮的残留再 kill；本脚本不会替你杀进程。".format(
                    port, label or "验证进程", port))


def wait_for(fn, timeout, step=1.5):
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
        return []
    try:
        payload = json.loads(body)
    except ValueError:
        return []
    out = []
    for item in payload.get("data", {}).get("result") or []:
        try:
            out.append((item.get("metric") or {}, float(item["value"][1])))
        except (KeyError, IndexError, ValueError):
            continue
    return out


def prom_one(expr):
    got = prom(expr)
    return got[0][1] if got else None


# ---------------------------------------------------------------- 假机器人
class FakeBot(object):
    """升级消息的落点：适配器把文案翻成飞书/钉钉结构，POST 到这里。"""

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

    def hits(self, needle=None):
        with self.lock:
            if needle is None:
                return len(self.bodies)
            return sum(1 for b in self.bodies if needle in b)

    def stop(self):
        if self.server:
            self.server.shutdown()


# ---------------------------------------------------------------- 指标
LINE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{[^}]*\})?\s+(\S+)$")


def metrics():
    code, body = http("GET", "http://127.0.0.1:{}/metrics".format(ARGS.esc_port), timeout=5)
    if code != 200:
        return None
    out = {}
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        m = LINE.match(line.strip())
        if not m:
            continue
        try:
            out[m.group(1)] = float(m.group(2))
        except ValueError:
            continue
    return out


def status_of(port):
    code, body = http("GET", "http://127.0.0.1:{}/status".format(port), timeout=5)
    if code != 200:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def status():
    code, body = http("GET", "http://127.0.0.1:{}/status".format(ARGS.esc_port), timeout=5)
    if code != 200:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def tracked_names():
    """跟踪表里的 instance 集合。读不到就返回 None——返回空集合会让
    「它已经不在里面了」这种断言读一次假绿一次。"""
    snap = status()
    if not snap:
        return None
    return {item.get("instance") for item in snap.get("items") or []}


# ---------------------------------------------------------------- AM 载荷
def iso(dt):
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


fwd_log = "/tmp/yichen-escalation-fwd.log"
esc_log = "/tmp/yichen-escalation-esc.log"
RUN = 0


def inst(tag):
    return "escalation-probe-{}-{}:9999".format(tag, RUN)


def escalated_lines(instance):
    """升级进程日志里，这一台被升级过几次。整页投递会把别的告警一起带过去，
    所以计数只能看日志里按 instance 打的「已升级」行。"""
    try:
        with open(esc_log, encoding="utf-8", errors="replace") as f:
            return sum(1 for ln in f if "已升级" in ln and instance in ln)
    except (FileNotFoundError, NameError):
        return 0


def am_has(instance):
    """AM 里还有没有这台机器（不管 active 还是 resolved）。"""
    code, body = http("GET", "{}/api/v2/alerts".format(ARGS.am), timeout=5)
    if code != 200:
        return True
    try:
        return any((a.get("labels") or {}).get("instance") == instance
                   for a in json.loads(body))
    except ValueError:
        return True


def am_fire(tag, age_minutes, alertname="YichenServiceDown", severity="critical",
            ttl_minutes=40):
    now = datetime.now(tz=timezone.utc)
    payload = [{
        "labels": {
            "alertname": alertname,
            "severity": severity,
            "instance": inst(tag),
            "application": "yichen-monitoring",
            # 探针必须带 probe 标：140 起所有"AM 里在不在"的判据都按这个标排除探针。
            "probe": "escalation",
        },
        "annotations": {
            "summary": "升级用例 {}".format(tag),
            "description": "verify-alert-escalation 的 {} 号探针".format(tag),
        },
        "startsAt": iso(now - timedelta(minutes=age_minutes)),
        "endsAt": iso(now + timedelta(minutes=ttl_minutes)),
        "generatorURL": "http://127.0.0.1:{}/verify-alert-escalation".format(ARGS.esc_port),
    }]
    return http("POST", "{}/api/v2/alerts".format(ARGS.am), payload)


# 注意：这里没有 am_resolve。AM 不会把一条 active 的告警改回 resolved，
# 提交过去的 endsAt 也被忽略（状态还是 active，endsAt 还是原来那个未来时刻）。
# 想让一条告警恢复，只能给它一个短的 endsAt，等它自己到点。


# ---------------------------------------------------------------- 主流程
def main():
    global ARGS, BOT
    parser = argparse.ArgumentParser()
    parser.add_argument("--prom", default=os.environ.get("PROM", "http://127.0.0.1:9090"))
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--fwd-port", type=int, default=9100)
    parser.add_argument("--esc-port", type=int, default=9103)
    parser.add_argument("--bot-port", type=int, default=9113)
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--scrape-wait", type=float, default=60.0)
    # 反向证明用：压到 60 秒，D1 那条"2 分钟前的只算刚开始"就会立刻红。
    parser.add_argument("--after", type=float, default=600.0)
    parser.add_argument("--esc2-port", type=int, default=9105,
                        help="D2 的钟差反证实例（--after 30 + --dry-run，不动真群）")
    parser.add_argument("--blind-skew", action="store_true",
                        help="反证：D2 不给第二个实例注入钟差，看 D2 会不会红")
    parser.add_argument("--blind-for", action="store_true",
                        help="反证：D3 的第一个实例也不加规则的 for，看 D3 会不会红")
    parser.add_argument("--blind-level2", action="store_true",
                        help="反证：D4 的第一个实例也只喊一级，看 D4 会不会红")
    parser.add_argument("--blind-state", action="store_true",
                        help="反证：D5 重启后的那一波也不读状态文件，看 D5 会不会红")
    ARGS = parser.parse_args()

    # 每轮实例名都不同：AM 不会因为同 fingerprint 的新告警去改写 startsAt，
    # 适配器又按「status + alertname + startsAt」判页——固定名字第二遍跑必假红。
    global RUN
    RUN = int(time.time()) % 100000

    print("=" * 78)
    print("消息到了群里，但没人管：按时间升级")
    print("=" * 78)

    for path in (fwd_log, esc_log):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    require_free(ARGS.fwd_port, "群适配器")
    require_free(ARGS.esc_port, "升级进程")
    require_free(ARGS.bot_port, "假机器人")

    BOT = FakeBot(ARGS.bot_port)
    BOT.serve()
    info("假机器人起来了：127.0.0.1:{}（记下每条收到的内容）".format(ARGS.bot_port))

    fwd = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "alert-forward.py"),
         "--port", str(ARGS.fwd_port),
         "--feishu", "http://127.0.0.1:{}/feishu".format(ARGS.bot_port),
         "--dingtalk", "http://127.0.0.1:{}/dingtalk".format(ARGS.bot_port)],
        stdout=open(fwd_log, "w"), stderr=subprocess.STDOUT)
    PROCS.append(fwd)

    esc = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "alert-escalate.py"),
         "--port", str(ARGS.esc_port),
         "--am", ARGS.am,
         # 显式传校准源：不传就吃 PROM 环境变量，CI 与本机一旦不同就是两套前提
         "--prom", ARGS.prom,
         "--to", "http://127.0.0.1:{}/alert?channel=dingtalk".format(ARGS.fwd_port),
         "--after", str(ARGS.after),
         "--interval", str(ARGS.interval)],
        stdout=open(esc_log, "a"), stderr=subprocess.STDOUT)
    PROCS.append(esc)

    snap = wait_for(metrics, 20)
    if not snap:
        bad("A0 升级进程起来了", "{} 秒内 /metrics 读不出来，看 {}".format(20, esc_log))
        return finish()

    # ---------- A1 指标在 ----------
    need = ["yichen_alert_escalation_tracked", "yichen_alert_escalation_sent_total",
            "yichen_alert_escalation_oldest_seconds"]
    missing = [n for n in need if n not in (snap or {})]
    if missing:
        bad("A1 /metrics 有三项指标", "缺 {}".format(missing))
        return finish()
    ok("A1 /metrics 有三项指标",
       "tracked={}、sent_total={}、oldest={:.0f} 秒（心跳与未来 startsAt 都不进跟踪）".format(
           int(snap["yichen_alert_escalation_tracked"]),
           int(snap["yichen_alert_escalation_sent_total"]),
           snap["yichen_alert_escalation_oldest_seconds"]))

    # ---------- A2 Prometheus 抓到了它 ----------
    up = wait_for(lambda: 1 if prom_one('up{job="%s"} == 1' % JOB) == 1 else None,
                  ARGS.scrape_wait)
    if up:
        ok("A2 Prometheus 抓到了升级进程",
           'up{job="%s"} == 1（scrape 15 秒；改 prometheus.yml 要重启容器，本机没开 lifecycle）' % JOB)
    else:
        bad("A2 Prometheus 抓到了升级进程",
            'up{job="%s"} 不是 1——没加 job 或没重载，规则会永远看不到它' % JOB)
        info("prometheus.yml 的 job 要重启容器才生效，POST /-/reload 在本机返回 403")
        return finish()

    # ---------- B1 11 分钟前的告警会被升级 ----------
    am_fire("b1", 11)
    hit = wait_for(lambda: escalated_lines(inst("b1")) or None, 45)
    if hit:
        body = [b for b in BOT.bodies if inst("b1") in b][0]
        with_mark = MARK in body or "升级" in body
        ok("B1 11 分钟前的告警被升级",
           "假机器人收到 {} 条含该实例的请求，文案带升级标记={}".format(hit, with_mark))
    else:
        bad("B1 11 分钟前的告警被升级",
            "45 秒内日志里没有 {} 的升级行；看 {}".format(inst("b1"), esc_log))

    # ---------- B2 只升级一次 ----------
    time.sleep(ARGS.interval * 2 + 2)
    again = escalated_lines(inst("b1"))
    if again == 1:
        ok("B2 只升级一次",
           "又过了两轮，这台机器在日志里仍然只有 1 条升级——"
           "反复升级等于把升级也变成噪声")
    else:
        bad("B2 只升级一次",
            "这台机器被升级了 {} 次（应只 1 次）：账没记上，每轮都在重发".format(again))

    # ---------- C1 恢复后清账 ----------
    am_fire("c1", 11, ttl_minutes=0.1)
    if not wait_for(lambda: escalated_lines(inst("c1")) or None, 45):
        bad("C1 恢复后清账",
            "它得先被升级一次，但 45 秒内日志里没有 {} 的行；看 {}".format(
                inst("c1"), esc_log))
    else:
        # 只看本轮这台：上一轮 C2 造的 c1 还在 AM 里活着，按前缀匹配会把它算进来
        def cleared_now():
            names = tracked_names()
            if names is None:
                return None
            return True if inst("c1") not in names else None

        cleared = wait_for(cleared_now, 90)
        if cleared:
            ok("C1 恢复后清账",
               "endsAt 到点后连续 3 轮见不到就把它从跟踪表里删掉（tracked={}）".format(
                   int((metrics() or {}).get("yichen_alert_escalation_tracked", -1))))
        else:
            bad("C1 恢复后清账",
                "90 秒后它还在跟踪表里：{}".format(sorted(tracked_names())))

    # ---------- C2 再响一次能再升级 ----------
    # AM 里一个 fingerprint 只留一个条目：resolved 之后还要挂 1 分钟（resolve_timeout）
    # 才被删掉，这期间再推同一条是进不来的（不会复活、也不更新 startsAt）。
    # 所以「再响一次」必须等它真从 /api/v2/alerts 里消失。
    if not wait_for(lambda: not am_has(inst("c1")), 110):
        bad("C2 再响一次能再升级",
            "AM 里 {} 110 秒还没消失，推不进去；看 {}".format(inst("c1"), esc_log))
        return finish()

    code, msg = am_fire("c1", 11)
    if not wait_for(lambda: am_has(inst("c1")), 10):
        allam = json.loads(http("GET", "{}/api/v2/alerts".format(ARGS.am), timeout=5)[1] or "[]")
        near = [(a["labels"].get("instance"), a["status"]["state"])
                for a in allam if "escalation-probe-c1" in (a["labels"].get("instance") or "")]
        bad("C2 再响一次能再升级",
            "重新推上去之后 AM 里查不到 {}（AM 返回 {} {}）；同名近况={} 共 {} 条".format(
                inst("c1"), code, (msg or "")[:80], near[-3:], len(near)))
        return finish()

    before = escalated_lines(inst("c1"))
    again = wait_for(lambda: escalated_lines(inst("c1")) if
                     escalated_lines(inst("c1")) > before else None, 45)
    if again:
        ok("C2 再响一次能再升级",
           "同一台机器又收到一条升级（累计 {} 条）——清账不是为了少发，是为了下一次还能发".format(again))
    else:
        bad("C2 再响一次能再升级",
            "同一条再响之后没有新的升级（还是 {} 条）：说明账没清，这条以后永远升级不了".format(before))

    # ---------- D1 反证：2 分钟前的还没到阈值 ----------
    d_before = escalated_lines(inst("d1"))
    am_fire("d1", 2)
    time.sleep(ARGS.interval * 2 + 2)
    d_hits = escalated_lines(inst("d1")) - d_before
    if d_hits == 0:
        ok("D1 反证：2 分钟前的告警不升级",
           "阈值 {} 秒，2 分钟的只算「刚开始」，等了 {} 秒一条都没发".format(
               int(ARGS.after), int(ARGS.interval * 2 + 2)))
    else:
        bad("D1 反证：2 分钟前的告警不升级",
            "收到了 {} 条——阈值没生效（--after 被改小了，或者判据不是 startsAt）".format(d_hits))

    # ---------- E1 规则在且 bot="true" ----------
    code, body = http("GET", "{}/api/v1/rules?type=alert".format(ARGS.prom))
    found = None
    total = 0
    if code == 200:
        try:
            for group in json.loads(body).get("data", {}).get("groups", []):
                for rule in group.get("rules", []):
                    total += 1
                    if rule.get("name") == RULE:
                        found = rule
        except ValueError:
            found = None
    if found and (found.get("labels") or {}).get("bot") == "true":
        ok("E1 规则在且 bot=\"true\"",
           "{} 条规则里找到 {}——看门人自己也要被看，它死了没人升级".format(total, RULE))
    else:
        bad("E1 规则在且 bot=\"true\"",
            "Prometheus 里没找到 {} 或标签不对（labels={}）".format(
                RULE, (found or {}).get("labels")))

    # ---------- F1 反证：心跳不升级 ----------
    f_before = escalated_lines(inst("f1"))
    am_fire("f1", 30, alertname="YichenWatchdog", severity="critical")
    time.sleep(ARGS.interval * 2 + 2)
    f_hits = escalated_lines(inst("f1")) - f_before
    if f_hits == 0:
        ok("F1 反证：心跳不升级",
           "30 分钟前、severity=critical 的 YichenWatchdog 一条都没升级——"
           "探针不是故障，不按名字排除就会每轮升级一条「心跳三天没人管」")
    else:
        bad("F1 反证：心跳不升级",
            "心跳被升级了 {} 次：探针排除没生效（{}）".format(f_hits, inst("f1")))

    # ---------- D2 升级的 10 分钟是两台机器的 10 分钟 ----------
    # startsAt 是 Prometheus 打的，`now - startsAt` 跨两台机器的钟。这里用独立实例
    # （--after 30 + --dry-run，不动真群）做一对反证：正常校准下 40 秒前的告警该升，
    # 把钟差改成 +30 秒后它就只算 10 秒、不该升。只测"不升"会假绿——任何原因不升都算过。
    require_free(ARGS.esc2_port, "钟差反证实例")
    skew_p_log = "/tmp/yichen-escalation-skew-p.log"
    skew_q_log = "/tmp/yichen-escalation-skew-q.log"

    def esc2(extra, logfile, blind_for=True, after="30", after2=None):
        """D2 只测钟差、D3 只测 for、D4 只测阶梯：反证开关只该影响被反证的那条判据
        （143 的教训）。after/after2 可覆盖，D4 要用很小的门槛否则一等就是几分钟。"""
        args = [sys.executable, os.path.join(SCRIPTS, "alert-escalate.py"),
                "--port", str(ARGS.esc2_port), "--am", ARGS.am, "--prom", ARGS.prom,
                "--to", "http://127.0.0.1:{}/alert?channel=dingtalk".format(ARGS.fwd_port),
                "--after", after, "--interval", "3", "--dry-run",
                "--calibrate-interval", "5", "--calibrate-stale", "600"]
        if after2 is not None:
            args.extend(["--after2", after2])
        if blind_for:
            args.append("--blind-for")
        args.extend(extra)
        proc = subprocess.Popen(args, stdout=open(logfile, "a"),
                                stderr=subprocess.STDOUT)
        PROCS.append(proc)
        return proc

    def esc2_item(instance):
        snap = status_of(ARGS.esc2_port)
        if not snap:
            return None
        for item in snap.get("items") or []:
            if item.get("instance") == instance:
                return item
        return None

    def esc2_up():
        return wait_for(lambda: status_of(ARGS.esc2_port), 20)

    def esc2_gone():
        """等端口真的释放：同一个端口要连起两个实例，不能靠 sleep 赌。"""
        def free():
            with socket.socket() as sock:
                sock.settimeout(0.4)
                return sock.connect_ex(("127.0.0.1", ARGS.esc2_port)) != 0
        return wait_for(free, 20)

    def stop_proc(proc):
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def p_escalated():
        item = esc2_item(inst("skew-p"))
        return item if item and item.get("escalatedAt") else None

    # P：正常校准，40 秒前的那条必须升级
    proc_p = esc2([], skew_p_log)
    p_snap = esc2_up()
    am_fire("skew-p", 40 / 60.0)
    p_item = wait_for(p_escalated, 25)
    p_skew = None if not p_snap else p_snap.get("skew")
    stop_proc(proc_p)
    esc2_gone()

    # Q：同一份 40 秒前的载荷，判据的钟差换成 +30 秒 → 只剩 10 秒，不该升级
    q_extra = [] if ARGS.blind_skew else ["--inject-skew", "30"]
    proc_q = esc2(q_extra, skew_q_log)
    esc2_up()
    am_fire("skew-q", 40 / 60.0)
    time.sleep(12)
    q_item = esc2_item(inst("skew-q"))
    stop_proc(proc_q)
    esc2_gone()

    p_age = None if not p_item else p_item.get("ageSeconds")
    p_basis = None if not p_item else p_item.get("ageBasis")
    q_age = None if not q_item else q_item.get("ageSeconds")
    q_esc = None if not q_item else q_item.get("escalatedAt")
    if p_item and p_skew is not None and q_item and not q_esc:
        ok("D2 升级的 10 分钟是两台机器的 10 分钟",
           "同一份「40 秒前」的告警：正常校准（钟差 {} 秒）按 {} 秒升了；"
           "把钟差改成 +30 后只算 {} 秒，没升（阈值 30）——{}".format(
               p_skew, p_age, q_age, p_basis or "-"))
    else:
        bad("D2 升级的 10 分钟是两台机器的 10 分钟",
            "P：跟踪到={}、实测钟差={}、判据={}；Q：跟踪到={}、算成={} 秒、升级时间={}——"
            "钟差没进判据，那条「已经 10 分钟没人管」可能差着一整分钟（日志 {} / {}）".format(
                p_item is not None, p_skew, p_basis, q_item is not None, q_age, q_esc,
                skew_p_log, skew_q_log))

    # ---------- D3 起算点是"故障开始"，不是"for 满足" ----------
    # startsAt 是"for 满足"的时刻：一个 for: 60s 的规则，一条 10 秒前 startsAt 的告警，
    # 对应的故障其实已经在 70 秒前发生了。阈值 30 秒时它该升；不把 for 加回去就只算 10 秒。
    for_p_log = "/tmp/yichen-escalation-for-p.log"
    for_q_log = "/tmp/yichen-escalation-for-q.log"

    proc_fp = esc2([], for_p_log, blind_for=ARGS.blind_for)
    fp_snap = esc2_up()
    am_fire("for-p", 10 / 60.0)
    fp_item = wait_for(lambda: (lambda it: it if it and it.get("escalatedAt") else None)(
        esc2_item(inst("for-p"))), 25)
    fp_rules = None if not fp_snap else fp_snap.get("forRules")
    stop_proc(proc_fp)
    esc2_gone()

    proc_fq = esc2([], for_q_log, blind_for=True)
    esc2_up()
    am_fire("for-q", 10 / 60.0)
    time.sleep(12)
    fq_item = esc2_item(inst("for-q"))
    stop_proc(proc_fq)
    esc2_gone()

    fp_age = None if not fp_item else fp_item.get("ageSeconds")
    fp_basis = None if not fp_item else fp_item.get("ageBasis")
    fq_age = None if not fq_item else fq_item.get("ageSeconds")
    fq_esc = None if not fq_item else fq_item.get("escalatedAt")
    if fp_item and fp_rules and fq_item and not fq_esc:
        ok("D3 起算点是「故障开始」，不是「for 满足」",
           "同一份「startsAt 在 10 秒前」的告警（规则 for: 60s，阈值 30）："
           "把 for 加回去按 {} 秒升了；不加只算 {} 秒、没升——规则表 {} 条，{}".format(
               fp_age, fq_age, fp_rules, fp_basis or "-"))
    else:
        bad("D3 起算点是「故障开始」，不是「for 满足」",
            "P：跟踪到={}、规则表={} 条、判据={}；Q：跟踪到={}、算成={} 秒、升级时间={}——"
            "for 没加回起算点，一条 for: 10m 的规则会让「多久没人管」少算 10 分钟"
            "（日志 {} / {}）".format(
                fp_item is not None, fp_rules, fp_basis, fq_item is not None,
                fq_age, fq_esc, for_p_log, for_q_log))

    # ---------- D4 喊了一次还是没人管：第二级换一套话 ----------
    # 135 的升级只喊一声；喊完还在，就再没有下一声了。`--after2` 是第二级：门槛过了
    # 再喊一次，但话不一样（【二次升级】）——第二级如果只是把第一页再发一遍，
    # 那第二次也照样被淹，这一层就白做了。门槛压到 5 秒 / 20 秒，不等真的 10 分钟。
    ladder_p_log = "/tmp/yichen-escalation-ladder-p.log"
    ladder_q_log = "/tmp/yichen-escalation-ladder-q.log"

    def read_text(path):
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                return handle.read()
        except FileNotFoundError:
            return ""

    def ladder_reached(instance):
        item = esc2_item(instance)
        return item if item and item.get("level", 0) >= 2 and item.get("level2At") else None

    # 这两个日志是 append 打开的：不先删，上一轮残留的「二次升级」会让判据假绿
    # （判据必须看 level，不能只看"日志里有没有这一行"）。
    for path in (ladder_p_log, ladder_q_log):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    proc_lp = esc2(["--blind-level2"] if ARGS.blind_level2 else [], ladder_p_log,
                   after="5", after2="20")
    esc2_up()
    am_fire("ladder-p", 0)
    lp_item = wait_for(lambda: ladder_reached(inst("ladder-p")), 50) \
        or esc2_item(inst("ladder-p"))
    stop_proc(proc_lp)
    esc2_gone()

    proc_lq = esc2(["--blind-level2"], ladder_q_log, after="5", after2="20")
    esc2_up()
    am_fire("ladder-q", 0)
    time.sleep(30)
    lq_item = esc2_item(inst("ladder-q"))
    stop_proc(proc_lq)
    esc2_gone()

    lp_age = None if not lp_item else lp_item.get("ageSeconds")
    lp_level = None if not lp_item else lp_item.get("level")
    lp_at = None if not lp_item else lp_item.get("level2At")
    lq_age = None if not lq_item else lq_item.get("ageSeconds")
    lq_level = None if not lq_item else lq_item.get("level")
    lq_at = None if not lq_item else lq_item.get("level2At")
    lp_text = read_text(ladder_p_log)
    lq_text = read_text(ladder_q_log)
    # P 必须真到第 2 级（level==2 且 level2At 有值）——只判"跟踪到"或"日志里有字样"
    # 会把"P 也只喊了一级"判成绿（本条反证的第一次跑就是这么假绿的）。
    if lp_item and lp_level == 2 and lp_at and lq_item and lq_level == 1 and not lq_at \
            and "二次升级" in lp_text and "二次升级" not in lq_text:
        ok("D4 喊了一次还是没人管，第二级换一套话再喊",
           "同一份「刚开始」的告警（门槛 5 秒 / 20 秒）：配了两级时 {} 秒就喊到第 2 级、"
           "文案是「二次升级」；关掉第二级（--blind-level2）到 {} 秒还停在第 1 级、"
           "日志里一次「二次升级」都没有".format(lp_age, lq_age))
    else:
        bad("D4 喊了一次还是没人管，第二级换一套话再喊",
            "P：跟踪到={}、级数={}、第二级时刻={}；Q：跟踪到={}、算成={} 秒、"
            "级数={}、第二级时刻={}、日志里有「二次升级」={}——喊完一声就没有下一声，"
            "第二次没人管照样没人知道（日志 {} / {}）".format(
                lp_item is not None, lp_level, lp_at, lq_item is not None,
                lq_age, lq_level, lq_at, "二次升级" in lq_text,
                ladder_p_log, ladder_q_log))

    # ---------- D5 记账跨重启：已经喊过的不许再喊一遍 ----------
    # 内存里的账一重启就没了，AM 里那批还 active 的告警从第 0 级重新爬。实测（148）：
    # 起实例灌一条告警，5 秒一级、20 秒二级；kill 掉再起，同一份载荷 27 秒时又喊了
    # 一次二级。所以账要落盘，键还得含 startsAt——恢复后又响是**新的一次故障**。
    state_p = "/tmp/yichen-escalation-state-p.json"
    wave1_log = "/tmp/yichen-escalation-state-w1.log"
    wave2_log = "/tmp/yichen-escalation-state-w2.log"
    wave3_log = "/tmp/yichen-escalation-state-w3.log"
    for path in (state_p, wave1_log, wave2_log, wave3_log):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    def waves(logfile, instance):
        """这一次实例运行里，这条告警被喊了几声（dry-run 也打这一行）。"""
        return sum(1 for line in read_text(logfile).splitlines()
                   if instance in line and ("该升级" in line or "该二次升级" in line))

    proc_w1 = esc2(["--state-file", state_p], wave1_log, after="5", after2="20")
    esc2_up()
    am_fire("state-p", 0)
    w1_item = wait_for(lambda: ladder_reached(inst("state-p")), 50)
    stop_proc(proc_w1)
    esc2_gone()
    w1 = waves(wave1_log, inst("state-p"))

    # 第二次起：同一份载荷还在 AM 里，同一个状态文件——一声都不该再发
    wave2_extra = ["--state-file", state_p]
    if ARGS.blind_state:
        wave2_extra.append("--blind-state")
    proc_w2 = esc2(wave2_extra, wave2_log, after="5", after2="20")
    w2_snap = esc2_up()
    time.sleep(15)
    w2_item = esc2_item(inst("state-p"))
    stop_proc(proc_w2)
    esc2_gone()
    w2 = waves(wave2_log, inst("state-p"))

    # 第三次起：--blind-state，不许读账——必须又喊一声（这条让它能红）
    proc_w3 = esc2(["--state-file", state_p, "--blind-state"], wave3_log,
                   after="5", after2="20")
    esc2_up()
    time.sleep(12)
    stop_proc(proc_w3)
    esc2_gone()
    w3 = waves(wave3_log, inst("state-p"))

    w2_level = None if not w2_item else w2_item.get("level")
    w2_restored = None if not w2_snap else w2_snap.get("stateRestored")
    if w1_item and w1 == 2 and w2_level == 2 and w2 == 0 and w3 >= 1:
        ok("D5 记账跨重启：重启后不再重喊",
           "第一波喊了 {} 声（一级 + 二级）；重启后读回 {} 条账、这条 still 第 {} 级、"
           "又喊了 {} 声；命令行上加 --blind-state 才又喊 {} 声".format(
               w1, w2_restored, w2_level, w2, w3))
    else:
        bad("D5 记账跨重启：重启后不再重喊",
            "第一波 {} 声（期望 2）、第二波 {} 声（期望 0，level={}、恢复账 {} 条）、"
            "第三波 {} 声（期望 ≥1）——账没跨重启，进程重启一次就把已经喊过的再喊一遍"
            "（日志 {} / {} / {}，状态 {}）".format(
                w1, w2, w2_level, w2_restored, w3, wave1_log, wave2_log, wave3_log, state_p))

    return finish()


def stop_all():
    for proc in PROCS:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass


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
