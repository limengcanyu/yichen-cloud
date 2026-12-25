#!/usr/bin/env python3
"""投递成功 ≠ 被看见——134 补的是 133 剩下的"最后一步"。

133 之后，链条是
`Prometheus → AM → 适配器 → 群`，guard 死了也有人喊。可这一整条里，
**只有群里真的出现了那条消息**才算送到；而适配器拿到 HTTP 200 只能说明
"webhook 收下了"。机器人被踢出群、token 过期、群解散——这三种情况下
适配器每次都 200，链路全绿，群里一条都没有。

真解不是让适配器"投递失败时自己喊"（它是坏通道的一部分，等于用坏通道报通道坏），
而是**按渠道记账 + 用另一条渠道喊**：

    yichen_alert_forward_last_success_seconds{channel}   这个数字不走了 = 这个渠道死了
    yichen_alert_forward_consecutive_failures{channel}   连续挂了几次
    yichen_alert_forward_now_seconds{channel}            适配器自己的时钟

规则 `YichenAlertChannelDead`（`bot="cross"`）报出来，AM 把它路由到
`group-bot-secondary` → `http://host.docker.internal:9100/alert?channel=dingtalk`，
也就是**绕开死掉的那个渠道**，用另一条喊。

九项：
  A1 `/metrics` 有那几组指标，`last_success` 初值 0（从没成功过不能算"死了"）
  A2 Prometheus 抓到了适配器（`up{job="alert-forward"} == 1`）
  B1 投一页：两个渠道各 +1 成功，`last_success` 往前走
  B2 飞书切坏（假机器人回 19021）再投一页：飞书失败 +1、钉钉仍成功
  B3 `last_success{feishu}` 冻住不动——判据是"会走的数字"，这里它不走了
  B4 规则在，且标签是 `bot="cross"`
  C1 飞书恢复：`consecutive_failures{feishu}` 归零、`last_success` 重新往前走
  B5 跨通道兜底：`bot="cross"` 的告警只落到钉钉，飞书那边一次都没收到
  D1 反证：同一页不带 `?channel=`，两个渠道都收到
     ——证明 B5 的"只走钉钉"是 URL 参数起的作用，不是飞书恰好坏了

15 分钟那个时间窗不在脚本里等：它由 `rules_test.yml` 的 promtool 用例钉住
（喂 `now - 901` 与 `now - 899` 两个值）。运行时验的是数据面（数字会不会冻）
与路由面（`?channel=` 挡不挡得住另一条）。

用法：
    python3 scripts/verify-alert-channel-dead.py

需要：Prometheus 9090（已加载 `job_name: alert-forward`）、Alertmanager 9093
（已加载 `bot="cross"` 路由）、宿主机 9100 与 9112 空闲。
只起停自己拉起的适配器和假机器人，不动任何别人的容器。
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

ALERT = "YichenAlertChannelDead"
JOB = "alert-forward"
FEISHU = "feishu"
DINGTALK = "dingtalk"
BOT_PATH = {FEISHU: "/feishu", DINGTALK: "/dingtalk"}

ARGS = None
BOT = None
RUN = int(time.time())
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


# ---------------------------------------------------------------- 假机器人
# 两个"群"，同一个进程不同 path。codes 可切：0 = 收下了，19021 = 机器人不在群里
# （飞书这个错误码是实测口径，钉钉用 errcode 非 0）。
class FakeBot(object):
    def __init__(self, port):
        self.port = port
        self.codes = {FEISHU: 0, DINGTALK: 0}
        self.hits = {FEISHU: 0, DINGTALK: 0}
        self.lock = threading.Lock()
        self.server = None

    def serve(self):
        bot = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                path = urllib.parse.urlparse(self.path).path.rstrip("/")
                channel = next((c for c, p in BOT_PATH.items() if p == path), None)
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8", "replace")
                with bot.lock:
                    if channel:
                        bot.hits[channel] += 1
                    code = bot.codes.get(channel, 0)
                if channel == FEISHU:
                    payload = {"code": code, "msg": "success" if code == 0 else "bot not in chat"}
                else:
                    payload = {"errcode": code, "errmsg": "ok" if code == 0 else "invalid token"}
                raw = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                info("假机器人 {} 收到一条（{} 字节，回 {}）".format(
                    channel or "?", len(body), code))

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def set_code(self, channel, code):
        with self.lock:
            self.codes[channel] = code

    def hit(self, channel):
        with self.lock:
            return self.hits[channel]

    def stop(self):
        if self.server:
            self.server.shutdown()


# ---------------------------------------------------------------- 适配器指标
METRIC_LINE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+(\S+)$")
LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')


def stats():
    """读 /metrics，返回 {'ok':{}, 'fail':{}, 'last':{}, 'consec':{}, 'now':{}}。"""
    code, body = http("GET", "http://127.0.0.1:{}/metrics".format(ARGS.fwd_port), timeout=5)
    if code != 200:
        return None
    out = {"ok": {}, "fail": {}, "last": {}, "consec": {}, "now": {}}
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        m = METRIC_LINE.match(line.strip())
        if not m:
            continue
        name, raw_labels, raw_value = m.group(1), m.group(2) or "", m.group(3)
        labels = dict(LABEL.findall(raw_labels))
        channel = labels.get("channel")
        if not channel:
            continue
        try:
            value = float(raw_value)
        except ValueError:
            continue
        if name == "yichen_alert_forward_delivery_total":
            out[labels.get("result") or "unknown"][channel] = value
        elif name == "yichen_alert_forward_last_success_seconds":
            out["last"][channel] = value
        elif name == "yichen_alert_forward_consecutive_failures":
            out["consec"][channel] = value
        elif name == "yichen_alert_forward_now_seconds":
            out["now"][channel] = value
    return out


def num(snap, key, channel):
    if not snap:
        return None
    return snap.get(key, {}).get(channel)


# ---------------------------------------------------------------- 载荷
def page(tag, alertname="YichenServiceDown", bot="true"):
    """一页告警。tag 必须每次不同：适配器按整页内容去重，重复页会被跳过且不记账。"""
    now = datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "version": "4",
        "status": "firing",
        "alerts": [{
            "status": "firing",
            "labels": {
                "alertname": alertname,
                "severity": "critical",
                "bot": bot,
                "application": "yichen-monitoring",
                "instance": "channel-dead-{}-{}:8201".format(tag, RUN),
            },
            "annotations": {
                "summary": "渠道自证用例 {}".format(tag),
                "description": "verify-alert-channel-dead 第 {}-{} 页".format(tag, RUN),
            },
            "startsAt": now,
            "endsAt": "0001-01-01T00:00:00Z",
            "generatorURL": "http://127.0.0.1:{}/verify-alert-channel-dead".format(ARGS.fwd_port),
        }],
    }


def deliver_page(tag, only=None, alertname="YichenServiceDown"):
    url = "http://127.0.0.1:{}/alert".format(ARGS.fwd_port)
    if only:
        url += "?channel={}".format(only)
    return http("POST", url, page(tag, alertname=alertname))


def am_push(tag, bot="cross", alertname=ALERT, ttl_minutes=8):
    now = datetime.now(tz=timezone.utc)
    payload = [{
        "labels": {
            "alertname": alertname,
            "severity": "critical",
            "bot": bot,
            "channel": FEISHU,
            "application": "yichen-monitoring",
            "instance": "channel-dead-{}-{}:9100".format(tag, RUN),
        },
        "annotations": {
            "summary": "群渠道 {} 已经 15 分钟没有过成功投递".format(FEISHU),
            "description": "verify-alert-channel-dead 手造，tag={}".format(tag),
        },
        "startsAt": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "endsAt": (now + timedelta(minutes=ttl_minutes))
                        .isoformat(timespec="seconds").replace("+00:00", "Z"),
        "generatorURL": "http://127.0.0.1:{}/verify-alert-channel-dead".format(ARGS.fwd_port),
    }]
    return http("POST", "{}/api/v2/alerts".format(ARGS.am), payload)


def am_routes_loaded():
    """AM 的当前配置里有没有那条"只发钉钉"的出口。"""
    code, body = http("GET", "{}/api/v2/status".format(ARGS.am))
    if code != 200:
        return None
    try:
        config = json.loads(body).get("config", {}).get("original", "")
    except ValueError:
        return None
    # webhook 的 url 在 /api/v2/status 里是 <secret>（AM 把整个 URL 当凭据藏了），
    # 所以 `?channel=dingtalk` 读不出来——参数对不对只能靠行为验：B5 发一条
    # bot="cross" 的告警，看钉钉收到、飞书没收到。这里只验路由与 matcher 在不在。
    return {
        "receiver": "group-bot-secondary" in config,
        "cross": 'bot="cross"' in config.replace("'", '"'),
    }


def am_reload():
    for _ in range(2):
        code, _ = http("POST", "{}/-/reload".format(ARGS.am), timeout=10)
        if code == 200:
            return True
        time.sleep(2)
    return False


# ---------------------------------------------------------------- 主流程
def main():
    global ARGS, BOT
    parser = argparse.ArgumentParser()
    parser.add_argument("--prom", default=os.environ.get("PROM", "http://127.0.0.1:9090"))
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--fwd-port", type=int, default=9100)
    parser.add_argument("--bot-port", type=int, default=9112)
    parser.add_argument("--scrape-wait", type=float, default=60.0)
    parser.add_argument("--am-wait", type=float, default=40.0)
    ARGS = parser.parse_args()

    print("=" * 78)
    print("投递成功 ≠ 被看见：渠道哑了谁去喊")
    print("=" * 78)

    fwd_log = "/tmp/yichen-channel-dead-fwd.log"
    try:
        os.remove(fwd_log)
    except FileNotFoundError:
        pass

    require_free(ARGS.fwd_port, "群适配器")
    require_free(ARGS.bot_port, "假机器人")

    bot = FakeBot(ARGS.bot_port)
    BOT = bot
    bot.serve()
    info("假机器人起来了：127.0.0.1:{}（/feishu、/dingtalk，都回 code=0）".format(ARGS.bot_port))

    fwd = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "alert-forward.py"),
         "--port", str(ARGS.fwd_port),
         "--feishu", "http://127.0.0.1:{}/feishu".format(ARGS.bot_port),
         "--dingtalk", "http://127.0.0.1:{}/dingtalk".format(ARGS.bot_port)],
        stdout=open(fwd_log, "w"), stderr=subprocess.STDOUT)
    PROCS.append(fwd)

    snap = wait_for(stats, 20)
    if not snap:
        bad("A0 适配器起来了", "{} 秒内 /metrics 读不出来，看 {}".format(20, fwd_log))
        return finish()

    # ---------- A1 指标在，初值 0 ----------
    need = [("ok", FEISHU), ("ok", DINGTALK), ("fail", FEISHU), ("last", FEISHU),
            ("last", DINGTALK), ("consec", FEISHU), ("now", FEISHU)]
    missing = [k for k, c in need if num(snap, k, c) is None]
    if missing:
        bad("A1 /metrics 有四组指标", "缺 {}".format(missing))
    else:
        # 进程一上来 AM 可能就在推（后台还有别的告警在重推），所以"必然为 0"是错的判据；
        # 要的是自洽：0 ≤ last_success ≤ now。"从未成功过 = 0"那一半由 rules_test 的
        # 0 值用例守（`> 0` 门闩），不在这里靠运气。
        bad_last = [c for c in (FEISHU, DINGTALK)
                    if not (0 <= (num(snap, "last", c) or 0) <= (num(snap, "now", c) or 0))]
        if bad_last:
            bad("A1 /metrics 有四组指标",
                "last_success 不合理（应 0 ≤ last ≤ now）：{}".format(
                    {c: (num(snap, "last", c), num(snap, "now", c)) for c in bad_last}))
        else:
            ok("A1 /metrics 有四组指标",
               "delivery/last_success/consecutive/now 都在；last_success 起始 "
               "feishu={:.0f} dingtalk={:.0f}（0 = 从未成功过）".format(
                   num(snap, "last", FEISHU), num(snap, "last", DINGTALK)))

    # ---------- A2 Prometheus 抓到了它 ----------
    up = wait_for(lambda: prom_one('up{job="%s"} == 1' % JOB), ARGS.scrape_wait)
    if up == 1:
        ok("A2 Prometheus 抓到了适配器",
           'up{job="%s"} == 1（scrape 间隔 15 秒，新 job 要先重载/重启 Prometheus）' % JOB)
    else:
        bad("A2 Prometheus 抓到了适配器",
            'up{job="%s"} 不是 1；prometheus.yml 加了 job 但没重载的话，规则永远看不到这些指标' % JOB)
        info("Prometheus 没开 --web.enable-lifecycle，POST /-/reload 会 403；改 scrape 配置要重启容器")
        return finish()

    # ---------- B1 一页，两个渠道都成功 ----------
    before = stats()
    code, body = deliver_page("b1")
    after = wait_for(lambda: stats() if (num(stats(), "ok", DINGTALK) or 0)
                     > (num(before, "ok", DINGTALK) or 0) else None, 15)
    after = after or stats()
    d_ok_f = (num(after, "ok", FEISHU) or 0) - (num(before, "ok", FEISHU) or 0)
    d_ok_d = (num(after, "ok", DINGTALK) or 0) - (num(before, "ok", DINGTALK) or 0)
    if code == 200 and d_ok_f == 1 and d_ok_d == 1:
        ok("B1 一页两渠道各 +1",
           "ok{{feishu}} {:.0f}→{:.0f}，ok{{dingtalk}} {:.0f}→{:.0f}".format(
               num(before, "ok", FEISHU), num(after, "ok", FEISHU),
               num(before, "ok", DINGTALK), num(after, "ok", DINGTALK)))
    else:
        bad("B1 一页两渠道各 +1",
            "POST={}，feishu +{}、dingtalk +{}（各应为 1）".format(code, d_ok_f, d_ok_d))
    last_after_b1 = num(after, "last", FEISHU) or 0
    if last_after_b1 > 0:
        ok("B1b last_success 记上了时刻",
           "last_success{{feishu}} = {:.3f}（不再是 0——判据从这里开始有值可看）".format(last_after_b1))

    # ---------- B2 飞书切坏 ----------
    bot.set_code(FEISHU, 19021)
    info("飞书假机器人切成 code=19021（机器人不在群里）")
    before = stats()
    deliver_page("b2")
    after = wait_for(lambda: stats() if (num(stats(), "fail", FEISHU) or 0)
                     > (num(before, "fail", FEISHU) or 0) else None, 15)
    after = after or stats()
    d_fail_f = (num(after, "fail", FEISHU) or 0) - (num(before, "fail", FEISHU) or 0)
    d_ok_d = (num(after, "ok", DINGTALK) or 0) - (num(before, "ok", DINGTALK) or 0)
    if d_fail_f == 1 and d_ok_d == 1:
        ok("B2 飞书坏了，只有飞书记账",
           "fail{{feishu}} +1（{:.0f}），ok{{dingtalk}} 仍 +1——记账是按渠道分的".format(
               num(after, "fail", FEISHU)))
    else:
        bad("B2 飞书坏了，只有飞书记账",
            "feishu 失败 +{}（应 1）、dingtalk 成功 +{}（应 1）".format(d_fail_f, d_ok_d))

    # ---------- B3 last_success 冻住 ----------
    frozen = num(after, "last", FEISHU) or 0
    time.sleep(2)
    deliver_page("b3")
    time.sleep(1.5)
    later = stats()
    still = num(later, "last", FEISHU) or 0
    moved_d = (num(later, "last", DINGTALK) or 0) > (num(after, "last", DINGTALK) or 0)
    if abs(still - frozen) < 0.001 and frozen > 0 and moved_d:
        ok("B3 last_success{feishu} 冻住了",
           "还是 {:.3f}，同时 last_success{{dingtalk}} 还在往前走——"
           "一个在走、一个不走，才是可判的".format(still))
    else:
        bad("B3 last_success{feishu} 冻住了",
            "feishu {:0.3f}→{:0.3f}（应不变），dingtalk 前进={}".format(frozen, still, moved_d))
    info("规则看的就是这个差：now - last_success > 900 秒（15 分钟）")

    # ---------- B4 规则在，标签对 ----------
    code, body = http("GET", "{}/api/v1/rules?type=alert".format(ARGS.prom))
    found = None
    if code == 200:
        try:
            for group in json.loads(body).get("data", {}).get("groups", []):
                for rule in group.get("rules", []):
                    if rule.get("name") == ALERT:
                        found = rule
        except ValueError:
            found = None
    if found and (found.get("labels") or {}).get("bot") == "cross":
        ok("B4 规则在且 bot=\"cross\"",
           "{} 条规则里找到 {}（expr 里含 now_seconds，bot=cross 才会走钉钉那一路）".format(
               sum(len(g.get("rules", [])) for g in
                   json.loads(body)["data"]["groups"]), ALERT))
    else:
        bad("B4 规则在且 bot=\"cross\"",
            "Prometheus 里没找到 {} 或 bot 标签不对（labels={}）".format(
                ALERT, (found or {}).get("labels")))

    # ---------- C1 飞书恢复 ----------
    bot.set_code(FEISHU, 0)
    info("飞书假机器人恢复 code=0")
    before = stats()
    deliver_page("c1")
    after = wait_for(lambda: stats() if (num(stats(), "consec", FEISHU) == 0) else None, 15)
    after = after or stats()
    consec = num(after, "consec", FEISHU)
    moved = (num(after, "last", FEISHU) or 0) > (num(before, "last", FEISHU) or 0)
    if consec == 0 and moved:
        ok("C1 恢复后归零",
           "consecutive_failures{{feishu}} = 0、last_success 重新前进——"
           "渠道病情自愈，规则自己就不再响")
    else:
        bad("C1 恢复后归零",
            "consec={}（应 0）、last_success 前进={}".format(consec, moved))

    # ---------- B5 跨通道兜底 ----------
    routes = am_routes_loaded()
    if not routes or not all(routes.values()):
        info("AM 里没读到新路由，先 reload 一次：{}".format(routes))
        am_reload()
        time.sleep(2)
        routes = am_routes_loaded()
    if not routes or not all(routes.values()):
        bad("B5 跨通道兜底只走钉钉",
            "AM 配置里没加载 group-bot-secondary 或 bot=\"cross\" 路由：{}".format(routes))
    else:
        hf, hd = bot.hit(FEISHU), bot.hit(DINGTALK)
        snap_before = stats()
        code, body = am_push("b5")
        got = wait_for(lambda: stats() if (num(stats(), "ok", DINGTALK) or 0)
                       > (num(snap_before, "ok", DINGTALK) or 0) else None, ARGS.am_wait)
        snap_after = got or stats()
        d_ok_f = (num(snap_after, "ok", FEISHU) or 0) - (num(snap_before, "ok", FEISHU) or 0)
        d_ok_d = (num(snap_after, "ok", DINGTALK) or 0) - (num(snap_before, "ok", DINGTALK) or 0)
        dhit_f = bot.hit(FEISHU) - hf
        dhit_d = bot.hit(DINGTALK) - hd
        if code in (200, 202) and d_ok_d >= 1 and d_ok_f == 0 and dhit_f == 0 and dhit_d >= 1:
            ok("B5 跨通道兜底只走钉钉",
               "AM 收下 alert（{}），钉钉 +{:.0f}、飞书 +0，假机器人侧也印证："
               "钉钉收到 {} 条、飞书 0 条".format(code, d_ok_d, dhit_d))
        else:
            bad("B5 跨通道兜底只走钉钉",
                "AM={}，钉钉 +{:.0f}、飞书 +{:.0f}，假机器人侧 钉钉+{} 飞书+{}".format(
                    code, d_ok_d, d_ok_f, dhit_d, dhit_f))
        # 收尾：把这条手造告警标成已恢复，别让它在 AM 里挂 8 分钟
        am_resolve("b5")

    # ---------- D1 反证：不带参数两渠道都收到 ----------
    before = stats()
    deliver_page("d1")
    after = wait_for(lambda: stats() if ((num(stats(), "ok", FEISHU) or 0)
                                         > (num(before, "ok", FEISHU) or 0)
                                         and (num(stats(), "ok", DINGTALK) or 0)
                                         > (num(before, "ok", DINGTALK) or 0)) else None, 15)
    after = after or stats()
    d_ok_f = (num(after, "ok", FEISHU) or 0) - (num(before, "ok", FEISHU) or 0)
    d_ok_d = (num(after, "ok", DINGTALK) or 0) - (num(before, "ok", DINGTALK) or 0)
    if d_ok_f == 1 and d_ok_d == 1:
        ok("D1 反证：不写 ?channel 两渠道都收",
           "feishu +1、dingtalk +1——所以 B5 的\"只走钉钉\"是 URL 参数挡住的，"
           "不是飞书那会儿恰好坏了")
    else:
        bad("D1 反证：不写 ?channel 两渠道都收",
            "feishu +{}、dingtalk +{}（各应为 1）".format(d_ok_f, d_ok_d))

    return finish()


def am_resolve(tag):
    """把 B5 那条手造告警的 endsAt 拨到过去，让 AM 推一条 resolved 收尾。"""
    past = datetime.now(tz=timezone.utc)
    payload = [{
        "labels": {
            "alertname": ALERT,
            "severity": "critical",
            "bot": "cross",
            "channel": FEISHU,
            "application": "yichen-monitoring",
            "instance": "channel-dead-{}-{}:9100".format(tag, RUN),
        },
        "annotations": {"summary": "群渠道 feishu 已经 15 分钟没有过成功投递",
                        "description": "verify-alert-channel-dead 收尾 {}".format(RUN)},
        "startsAt": (past - timedelta(minutes=10)).isoformat(timespec="seconds")
                                                  .replace("+00:00", "Z"),
        "endsAt": (past - timedelta(seconds=1)).isoformat(timespec="seconds")
                                              .replace("+00:00", "Z"),
        "generatorURL": "http://127.0.0.1:{}/verify-alert-channel-dead".format(ARGS.fwd_port),
    }]
    http("POST", "{}/api/v2/alerts".format(ARGS.am), payload)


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
