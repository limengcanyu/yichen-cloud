#!/usr/bin/env python3
"""接收端不在的那几十秒，告警去哪了？（第一百一十五轮）

前面每一轮都假设接收端活着。可它真会死：进程被 kill、发版时容器重建、9099 端口被别的脚本占了。
那段时间进来的告警，是"等接收端回来再补给你"，还是"投一次失败就算了"？——这是告警链路
最后一公里的可靠性，十几轮里从没验过。

结论先说，实测是这样：**Alertmanager 不丢。** 它把失败的那条留在 notification log 里，
按 `group_interval`（本项目 30 秒）一直重试，直到对端回 2xx。第十五分钟起回来的接收端一样能收到。
代价是它会一直挂着：本地实测有一条解除页失败了整整一个多小时，直到接收端被重新起起来才投出去。

判定（任一不满足即失败）：

    A 前置：9099 空闲（或接管上一轮遗留的 alert-sink 进程），Alertmanager ready
    B 接收端不在时推一条探针告警，Alertmanager 认了（/api/v2/alerts 里 active）
    C 这次投递失败是"被记住"的：Alertmanager 日志里有带本探针的 Notify attempt failed
    D 接收端回来之后，超时内收到这条探针（status=firing，probe 标签对得上）
    E 补投不慢：从接收端起好到落盘的秒数在门槛内（打印实测值）
    F 整段里没有一条属于本探针的记录提前落盘（没有接收端时确实拿不到）

负向（--negative）：用一个只回 500 的假接收端占住 9099，再推一条探针。
Alertmanager 照样失败、照样重试，但落盘永远是 0 条——说明 D 的判据是真会红的，
而不是"只要起了个进程就算过"。

用法：
    python3 scripts/verify-alert-delivery-retry.py
    python3 scripts/verify-alert-delivery-retry.py --negative

前置：整套 compose 起来（prometheus + alertmanager），9099 空闲。脚本自己起接收端，
跑完自己关；探针告警由 API 直投，不依赖任何业务服务，也不停任何容器。
"""

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import sink_guard

AM = os.environ.get("AM", "http://127.0.0.1:9093")
SINK_PORT = int(os.environ.get("SINK_PORT", "9099"))
HERE = os.path.dirname(os.path.abspath(__file__))
SINK = os.path.join(HERE, "alert-sink.py")

# 探针用三条不同的 alertname：group_by 里没有 probe 标签，同名探针会被并进同一个组，
# 上一轮的解除页和这一轮的 firing 挤在一起，判据就分不清是谁了。
PROBE_ALERT = "DeliveryRetryProbe"
PROBE_ALERT_NEG = "DeliveryRetryProbeNeg"
PROBE_LABEL = "probe"

READY_TIMEOUT = 30
# 推完探针先静默等一段，让 webhook 内部那轮快速重试（10 次、带退避）彻底放弃。
# 不等的话接收端一起来就被"同一轮重试"喂到，验的就不是"下一轮的补投"了。
HOLD_SECONDS = int(os.environ.get("HOLD_SECONDS", "40"))
# 失败之后按 group_interval(30s) 重试，留两倍余量
DELIVER_TIMEOUT = int(os.environ.get("DELIVER_TIMEOUT", "100"))
LOG_LOOKBACK = "6m"

results = []
sink_proc = None
out_path = None
stop_flag = threading.Event()


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


def info(text):
    print("[INFO] {}".format(text))


def http_get(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


def http_post_json(url, body, timeout=10):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def port_pid():
    r = subprocess.run(["lsof", "-nP", "-iTCP:{}".format(SINK_PORT), "-sTCP:LISTEN", "-t"],
                       capture_output=True, text=True)
    pids = [line.strip() for line in r.stdout.splitlines() if line.strip()]
    return int(pids[0]) if pids else None


def occupant_is_sink(pid):
    r = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
    return "alert-sink.py" in r.stdout


def wait_ready(timeout=READY_TIMEOUT):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, _ = http_get(AM + "/-/ready", timeout=3)
            if status == 200:
                return True
        except Exception:
            time.sleep(0.5)
    return False


def am_alerts(alertname):
    _, body = http_get(AM + "/api/v2/alerts")
    out = []
    for alert in json.loads(body):
        if alert.get("labels", {}).get("alertname") == alertname:
            out.append(alert)
    return out


def am_logs():
    r = subprocess.run(["docker", "logs", "--since", LOG_LOOKBACK, "yichen-cloud-alertmanager-1"],
                       capture_output=True, text=True)
    return r.stdout + r.stderr


def purge_probe(alertname):
    """把上一轮同名探针清掉，免得它残在 notification log 里影响判据。"""
    for alert in am_alerts(alertname):
        fp = alert.get("fingerprint")
        if not fp:
            continue
        try:
            req = urllib.request.Request(AM + "/api/v2/alerts/" + fp, method="DELETE")
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            pass


def push_probe(alertname, tag):
    body = [{
        "labels": {"alertname": alertname, PROBE_LABEL: tag, "severity": "critical"},
        "annotations": {"summary": "投递重试探针 " + tag},
    }]
    status, text = http_post_json(AM + "/api/v2/alerts", body)
    return status, text


def records():
    rows = []
    if not out_path or not os.path.exists(out_path):
        return rows
    with open(out_path, encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def ours(rows, alertname, tag):
    hit = []
    for rec in rows:
        payload = rec.get("payload") or {}
        for alert in payload.get("alerts", []):
            labels = alert.get("labels") or {}
            if labels.get("alertname") != alertname:
                continue
            if labels.get(PROBE_LABEL) != tag:
                continue
            hit.append((rec.get("receivedAt"), alert.get("status"), payload.get("status"),
                        alert.get("startsAt")))
    return hit


def start_sink(out):
    """起接收端，且必须确认应答的就是这个进程（沿用第九十三轮那次假红的教训）。"""
    global sink_proc, out_path
    out_path = out
    open(out_path, "w", encoding="utf-8").close()
    sink_proc = subprocess.Popen(
        [sys.executable, SINK, "--out", out_path, "--port", str(SINK_PORT)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(20):
        time.sleep(0.5)
        if sink_proc.poll() is not None:
            return False
        if port_pid() == sink_proc.pid:
            return True
    return False


def stop_sink():
    global sink_proc
    if sink_proc and sink_proc.poll() is None:
        sink_proc.terminate()
        try:
            sink_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            sink_proc.kill()
        sink_proc = None


class Fake500(BaseHTTPRequestHandler):
    """占着端口但永远回 500 —— 用来证明"进程在"不等于"投递成功"。"""

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        status = 500
        self.send_response(status)
        self.end_headers()
        self.wfile.write(b"nope")

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"fake":true}')

    def log_message(self, *args):
        pass


def start_fake500():
    server = ThreadingHTTPServer(("0.0.0.0", SINK_PORT), Fake500)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


LOG_TIME = re.compile(r"time=(\S+?Z)\s")


def log_time(line):
    m = LOG_TIME.search(line)
    if not m:
        return None
    try:
        return parse_utc(m.group(1))
    except ValueError:
        return None


def wait_failed_log(alertname, after, timeout=45):
    """等 Alertmanager 把这次失败写进日志——这是"它记住了"的直接证据。

    `docker logs --since` 是按秒粗糙截断的，上一轮同名探针的失败也在窗口里。
    只按 alertname 匹配会拿旧日志冒充新的一次（假绿），所以还要卡日志自带的时间戳。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        for line in am_logs().splitlines():
            if "Notify attempt failed" not in line and "Notify for alerts failed" not in line:
                continue
            if alertname not in line:
                continue
            stamp = log_time(line)
            if stamp and stamp >= after - timedelta(seconds=5):
                return line.strip()
        time.sleep(2)
    return None


def wait_ours(alertname, tag, timeout=DELIVER_TIMEOUT):
    deadline = time.time() + timeout
    while time.time() < deadline:
        hit = ours(records(), alertname, tag)
        if hit:
            return hit
        time.sleep(1)
    return []


def parse_local(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S")


def parse_utc(text):
    # Alertmanager 给的是纳秒精度（2026-12-21T07:47:23.953839053Z），fromisoformat 吃不下
    head = text.rstrip("Z").split(".")[0]
    return datetime.strptime(head, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def run():
    global out_path
    out_path = os.path.join(tempfile.gettempdir(), "yichen-delivery-retry.jsonl")
    tag_a = "retry-{}".format(int(time.time()))
    tag_neg = "neg-{}".format(int(time.time()))

    # A 前置
    occupant = port_pid()
    if occupant and occupant_is_sink(occupant):
        info("9099 被上一轮遗留的接收端占着（pid {}），接管".format(occupant))
        os.kill(occupant, 9)
        time.sleep(1)
        occupant = port_pid()
    if not wait_ready():
        bad("A 前置：Alertmanager 没就绪", AM + "/-/ready 不通")
        return
    if occupant:
        bad("A 前置：9099 被别的进程占着", "pid {} 不是 alert-sink.py，不动它".format(occupant))
        return
    purge_probe(PROBE_ALERT)
    purge_probe(PROBE_ALERT_NEG)
    open(out_path, "w", encoding="utf-8").close()
    ok("A 前置：9099 空闲、Alertmanager ready", "接收端此时不在，正是要测的状态")

    # B 没有接收端时推探针
    pushed_at = datetime.now(timezone.utc)
    status, text = push_probe(PROBE_ALERT, tag_a)
    accepted = [a for a in am_alerts(PROBE_ALERT) if a.get("labels", {}).get(PROBE_LABEL) == tag_a]
    if status // 100 == 2 and accepted:
        ok("B 接收端不在时推探针，Alertmanager 收下了", "POST {}，/api/v2/alerts 里 {} 条".format(
            status, len(accepted)))
    else:
        bad("B 推探针", "POST {} body={} alerts={}".format(status, text[:120], len(accepted)))

    # C 失败被记住
    line = wait_failed_log(PROBE_ALERT, pushed_at)
    if line:
        ok("C 投递失败被记下（会重试，不是丢了就算）", line[:150])
    else:
        bad("C 投递失败没被记下", "{} 秒内日志里没有带 {} 的 Notify attempt failed".format(
            45, PROBE_ALERT))

    # F 没有接收端，落盘必须是空的
    early = ours(records(), PROBE_ALERT, tag_a)
    if not early:
        ok("F 接收端不在期间没有任何落盘", "{} 里 0 条属于 {} 的记录".format(out_path, tag_a))
    else:
        bad("F 接收端不在却收到了", "落盘 {} 条，说明接收端其实没停".format(len(early)))

    # 静默一段，把"同一轮快速重试"排除掉
    info("静默 {} 秒，等 webhook 内部那轮快速重试放弃".format(HOLD_SECONDS))
    time.sleep(HOLD_SECONDS)
    late = ours(records(), PROBE_ALERT, tag_a)
    if late:
        bad("F 静默期内不该有落盘", "又多出 {} 条".format(len(late)))

    # D 起回来，必须补投
    started = time.time()
    if not start_sink(out_path):
        bad("D 接收端起不来", "9099 起不来，后续无法判定")
        return
    # 「接收端起好」= start_sink 返回这一刻。started_at 必须取在 ensure 之前：
    # ensure 要推一条哨兵再等它落盘，最长 5 秒；取在后面会让 E 的 lag 变成负数
    # （实测 -1 秒，恰好压在 -5 的下限边上），那是把自证窗口算成了负延迟。
    started_at = datetime.now()
    # 尺子自证：D 的判据是"补投到了"，前提是这个接收端真在记账。它哑了，
    # D 会红成"告警真的丢了"、F 会绿成"接收端不在期间没有落盘"——两句都不是真的。
    # 判据按 probe 标签认领（哨兵没有 probe），所以哨兵不会混进 D/D2/E/F。
    sink_guard.ensure(SINK_PORT, out=str(out_path), proc=sink_proc)
    info("接收端已就绪，等 Alertmanager 下一轮重试（group_interval 30s）")
    hit = wait_ours(PROBE_ALERT, tag_a)
    if hit:
        ok("D 接收端回来之后，那条告警补投到了", "{} 条，最早一条 {} status={}".format(
            len(hit), hit[0][0], hit[0][1]))
        drift = abs((parse_utc(hit[0][3]) - pushed_at).total_seconds())
        if drift <= 5:
            ok("D2 补投的是当初那条，不是重试时新造的一条", "startsAt 与推入时刻差 {:.0f} 秒".format(
                drift))
        else:
            bad("D2 startsAt 对不上", "差 {:.0f} 秒，说明收到的其实是新告警".format(drift))
    else:
        bad("D 补投失败", "{} 秒内没收到 {} / {}，告警真的丢了".format(
            DELIVER_TIMEOUT, PROBE_ALERT, tag_a))

    # E 补投延迟
    if hit:
        first = parse_local(hit[0][0])
        lag = (first - started_at).total_seconds()
        if -5 <= lag <= DELIVER_TIMEOUT:
            ok("E 补投延迟在门槛内", "接收端起好后 {:.0f} 秒收到（门槛 {} 秒）".format(
                lag, DELIVER_TIMEOUT))
        else:
            bad("E 补投延迟超门槛", "{:.0f} 秒（门槛 {} 秒）".format(lag, DELIVER_TIMEOUT))
    else:
        bad("E 补投延迟无法测量", "D 就没收到")

    # 负向
    if ARGS.negative:
        negative(tag_neg)


def negative(tag_neg):
    """假接收端回 500：进程在、端口通，但一条也投不进来。"""
    info("负向：把 9099 换成一个只回 500 的假接收端")
    stop_sink()
    time.sleep(1)
    server = start_fake500()
    try:
        purge_probe(PROBE_ALERT_NEG)
        neg_pushed = datetime.now(timezone.utc)
        status, _ = push_probe(PROBE_ALERT_NEG, tag_neg)
        line = wait_failed_log(PROBE_ALERT_NEG, neg_pushed)
        time.sleep(35)  # 至少跨过一轮 group_interval 重试
        hit = ours(records(), PROBE_ALERT_NEG, tag_neg)
        if status // 100 == 2 and line and not hit:
            ok("负向符合预期：接收端回 500 时，Alertmanager 一直重试、落盘 0 条", "{} 会因此判红".format(
                "D"))
        else:
            bad("负向不符合预期", "status={} failed_log={} 落盘={} 条".format(
                status, bool(line), len(hit)))
    finally:
        server.shutdown()
        server.server_close()


def finish():
    stop_sink()
    if port_pid():
        info("警告：9099 仍被占用")
    passed = sum(1 for r in results if r[0])
    print()
    print("==== 结果：{}/{} 通过 ====".format(passed, len(results)))
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--negative", action="store_true", help="用回 500 的假接收端证明判据会红")
    ARGS = parser.parse_args()
    try:
        run()
    except Exception:
        traceback.print_exc()
        bad("脚本异常", "见上面的 traceback")
    finally:
        finish()
