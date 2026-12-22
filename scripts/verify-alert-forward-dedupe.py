#!/usr/bin/env python3
"""验"同一页重推"会不会把群刷爆，以及去重之后还漏不漏发。

Alertmanager 重推同一页是常态：
  - webhook 集成内部先带退避重试 10 次，全失败才报 will retry later；
  - 之后按 group_interval（30 秒）继续补投，直到拿到 2xx。
而"部分失败"（飞书成、钉钉 500）会让适配器回 502，于是**已经成功的那一侧**要陪着重推
十几次。去重的关键就在"按渠道记成功凭据"：

  - 只记成功：失败那次不能留痕，否则第一次重试就被自己挡掉；
  - 按渠道分开记：飞书成了不能顺带把钉钉也标成已发；
  - 指纹只看 (状态, alertname, startsAt)：annotations 会被 AM 补，alerts 顺序不保证稳定。
"""
import importlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("FORWARD_DEDUPE_PORT", "9120"))
FS_PORT = int(os.environ.get("FS_BOT_PORT", "9220"))
DT_PORT = int(os.environ.get("DT_BOT_PORT", "9221"))

HERE = os.path.dirname(os.path.abspath(__file__))
FORWARD = os.path.join(HERE, "alert-forward.py")


def alert(starts="2026-12-22T01:00:00Z", status="firing", name="DedupeProbe"):
    return {
        "status": status,
        "labels": {
            "alertname": name,
            "severity": "critical",
            "application": "yichen-order-service",
            "instance": "order-service:8204",
        },
        "annotations": {"summary": "order-service:8204 已下线"},
        "startsAt": starts,
        "endsAt": "0001-01-01T00:00:00Z",
    }


def page(alerts, status="firing"):
    return {
        "receiver": "probe",
        "status": status,
        "alerts": alerts,
        "groupLabels": {"alertname": alerts[0]["labels"]["alertname"] if alerts else "none"},
        "commonLabels": {},
        "commonAnnotations": {},
        "version": "4",
        "groupKey": '{}:{alertname="DedupeProbe"}',
    }


PAGE_A = page([alert()])

PASSED = []
FAILED = []


def ok(name, detail=""):
    PASSED.append(name)
    print(f"  [PASS] {name}" + (f" —— {detail}" if detail else ""))


def bad(name, detail=""):
    FAILED.append(name)
    print(f"  [FAIL] {name}" + (f" —— {detail}" if detail else ""))


def check(name, cond, detail=""):
    ok(name, detail) if cond else bad(name, detail)
    return cond


def port_free(port):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


class Bot:
    """假群机器人：code / body 可以中途改（模拟"这台机器刚才坏了、现在好了"）。"""

    def __init__(self, port, code=200, body='{"code":0}'):
        self.port = port
        self.code = code
        self.body = body
        self.hits = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = {"_raw": raw.decode(errors="replace")}
                outer.hits.append(data)
                payload = outer.body.encode()
                self.send_response(outer.code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def count(self):
        return len(self.hits)

    def fix(self, code=200, body='{"code":0}'):
        self.code = code
        self.body = body

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


LOG_PATH = f"/tmp/yichen-forward-dedupe-{PORT}.log"


def start_forward(*args):
    log = open(LOG_PATH, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, FORWARD, "--port", str(PORT)] + list(args),
        stdout=log, stderr=subprocess.STDOUT,
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/healthz", timeout=1) as resp:
                resp.read()
            return proc, log
        except Exception:
            time.sleep(0.2)
    proc.kill()
    raise RuntimeError("适配器没起来，看 " + LOG_PATH)


def stop_forward(proc, log):
    try:
        proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass
    try:
        log.close()
    except Exception:
        pass
    deadline = time.time() + 5
    while time.time() < deadline and not port_free(PORT):
        time.sleep(0.2)


def push(payload):
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/alert",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw or b"{}")
        except ValueError:
            return exc.code, {"_raw": raw.decode(errors="replace")}


def log_text():
    try:
        with open(LOG_PATH, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def main():
    print("同一页重推：去重会不会把该发的也挡掉")
    for port in (PORT, FS_PORT, DT_PORT):
        if not port_free(port):
            print(f"端口 {port} 被占用，先停掉占用者再跑")
            return 1

    fs = Bot(FS_PORT, 200, '{"code":0}')
    dt = Bot(DT_PORT, 200, '{"errcode":0}')
    proc, log = start_forward("--feishu", f"http://127.0.0.1:{FS_PORT}/hook",
                              "--dingtalk", f"http://127.0.0.1:{DT_PORT}/hook")
    try:
        # A 连推 3 次同一页
        statuses = []
        bodies = []
        for _ in range(3):
            s, b = push(PAGE_A)
            statuses.append(s)
            bodies.append(b)
            time.sleep(0.15)
        check("A 同一页连推 3 次只发 1 条",
              fs.count() == 1 and dt.count() == 1,
              f"飞书 {fs.count()} 条、钉钉 {dt.count()} 条")
        check("B 跳过时仍回 200 且标明跳过了谁",
              all(s == 200 for s in statuses)
              and bodies[0].get("skipped") is None
              and "feishu" in str(bodies[1].get("skipped")) and "dingtalk" in str(bodies[2].get("skipped")),
              f"三次回 {statuses}，第 2 次 skipped={bodies[1].get('skipped')}")
        check("C 日志说清楚为什么跳过",
              "跳过 feishu：同一页 300 秒内已投递成功过" in log_text(),
              "日志里有「跳过 feishu：同一页 300 秒内已投递成功过」")

        # D 换 startsAt：新的一页必须真发
        s, b = push(page([alert(starts="2026-12-22T01:05:00Z")]))
        check("D 换了 startsAt 就是新的一页，照发",
              s == 200 and fs.count() == 2 and dt.count() == 2 and not b.get("skipped"),
              f"回 {s}，飞书 {fs.count()} 条、钉钉 {dt.count()} 条")

        # E 两条告警顺序颠倒，指纹不该变
        two = [alert(name="DedupeProbeA"), alert(name="DedupeProbeB", starts="2026-12-22T01:01:00Z")]
        push(page(two))
        before_fs, before_dt = fs.count(), dt.count()
        push(page(list(reversed(two))))
        check("E 告警顺序颠倒算同一页",
              fs.count() == before_fs and dt.count() == before_dt,
              f"颠倒前后飞书 {before_fs}→{fs.count()}、钉钉 {before_dt}→{dt.count()}")

        # F 部分失败后重试：只补发失败的那一侧
        #   假机器人只要收到请求就记一笔，哪怕它回 500——所以失败那次也算进 count。
        fs.hits.clear()
        dt.hits.clear()
        fresh = page([alert(starts="2026-12-22T04:00:00Z")])
        dt.fix(500, "boom")
        s1, _b1 = push(fresh)
        dt.fix(200, '{"errcode":0}')
        s2, b2 = push(fresh)
        check("F 部分失败后重试只补发失败侧",
              s1 == 502 and s2 == 200 and fs.count() == 1 and dt.count() == 2
              and "feishu" in str(b2.get("skipped")),
              f"第一次 {s1}（钉钉 500），重试 {s2}：飞书 {fs.count()} 条（只 1 条，没陪着重推）、"
              f"钉钉 {dt.count()} 条（被拒 1 + 成功 1），skipped={b2.get('skipped')}")

        # G 失败那次不能留痕，否则重试会被自己挡掉
        fs.hits.clear()
        dt.hits.clear()
        # 这里刻意用"业务码失败"而不是 500：500 在 post_json 里就抛了，压根走不到记账那一步，
        # 只有 2xx + 业务码非 0 才能验出"失败被当成成功记下来"这种错。
        later = page([alert(starts="2026-12-22T02:00:00Z")])
        fs.fix(200, '{"code":19021,"msg":"sign match fail"}')
        s3, _b3 = push(later)
        fs.fix(200, '{"code":0}')
        s4, b4 = push(later)
        check("G 失败那次不记账，重试时照发",
              s3 == 502 and s4 == 200 and fs.count() == 2 and dt.count() == 1
              and "dingtalk" in str(b4.get("skipped")),
              f"失败那次 {s3}（200 但 code=19021），重试 {s4}：飞书 {fs.count()} 条"
              f"（被拒 1 + 成功 1，说明失败没被记成成功）、"
              f"钉钉 {dt.count()} 条（本就成功过，被跳过）")
        # K 坏条目不能让"算指纹"这一步崩掉
        #   上游中间件会把 alerts 数组改坏（塞字符串）。算指纹在 try 之外，一抛就是整批 502——
        #   这条是既有 15 项里「坏条目不拖垮整批」的回归版本：那次一加去重就红了。
        broken = {"receiver": "probe", "status": "firing", "version": "4",
                  "alerts": [alert(starts="2026-12-22T05:00:00Z"),
                             "这不是一条告警"],
                  "groupLabels": {}, "commonLabels": {}, "commonAnnotations": {}}
        s5, b5 = push(broken)
        s6, b6 = push(broken)
        check("K 坏条目照样算得出指纹",
              s5 == 200 and s6 == 200 and b5.get("skipped") is None and "feishu" in str(b6.get("skipped")),
              f"两次回 {s5}/{s6}，第二次 skipped={b6.get('skipped')}")
    finally:
        stop_forward(proc, log)
        fs.close()
        dt.close()

    # H --dedupe-ttl 0：关掉去重，连推 3 次就发 3 次
    fs = Bot(FS_PORT, 200, '{"code":0}')
    dt = Bot(DT_PORT, 200, '{"errcode":0}')
    proc, log = start_forward("--feishu", f"http://127.0.0.1:{FS_PORT}/hook",
                              "--dingtalk", f"http://127.0.0.1:{DT_PORT}/hook",
                              "--dedupe-ttl", "0")
    try:
        for _ in range(3):
            push(PAGE_A)
            time.sleep(0.15)
        check("H --dedupe-ttl 0 时不拦，3 次就发 3 次",
              fs.count() == 3 and dt.count() == 3,
              f"飞书 {fs.count()} 条、钉钉 {dt.count()} 条")
        check("I 关掉去重时启动日志说「未开去重」",
              "未开去重" in log_text(),
              "启动日志：" + log_text().splitlines()[0][:60])
    finally:
        stop_forward(proc, log)
        fs.close()
        dt.close()

    # J 纯函数：指纹的四个性质
    sys.path.insert(0, HERE)
    forward = importlib.import_module("alert-forward")
    fp = forward.page_fingerprint
    same_twice = fp("feishu", PAGE_A) == fp("feishu", PAGE_A)
    per_channel = fp("feishu", PAGE_A) != fp("dingtalk", PAGE_A)
    by_starts = fp("feishu", PAGE_A) != fp("feishu", page([alert(starts="2026-12-22T03:00:00Z")]))
    by_status = fp("feishu", PAGE_A) != fp("feishu", page([alert()], status="resolved"))
    order_free = fp("feishu", page([alert(name="A"), alert(name="B")])) == fp(
        "feishu", page([alert(name="B"), alert(name="A")]))
    wrong = []
    if not same_twice:
        wrong.append("同一页两次算成不同")
    if not per_channel:
        wrong.append("渠道没分开")
    if not by_starts:
        wrong.append("startsAt 没算进去")
    if not by_status:
        wrong.append("status 没算进去")
    if not order_free:
        wrong.append("顺序敏感")
    check("J 指纹：稳定、按渠道、认 startsAt/status、顺序无关", not wrong,
          "五条性质都满足" if not wrong else "；".join(wrong))

    print(f"\n{len(PASSED)}/{len(PASSED) + len(FAILED)} 通过")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback

        traceback.print_exc()
        sys.exit(2)
