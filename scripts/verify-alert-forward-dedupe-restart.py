#!/usr/bin/env python3
"""验"重启之后还记得上次发过什么"：去重表落盘。

背景：内存里的去重表一重启就空，而 Alertmanager 的重试队列不重启。实测（第一百二十轮末尾）：

    进程 1：推同一页 2 次 → 飞书 1 条（第 2 次被跳）
    杀掉重启：再推同一页   → 飞书 2 条（去重表空了，AM 的重试正好撞上）

所以给一个可选的落盘文件：启动时读回未过期的键（顺手压缩掉过期的），运行期成功即追加一行。
本脚本要证的就是这条链真的接上了，以及"没配文件时行为不变"。
"""
import importlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("FORWARD_RESTART_PORT", "9130"))
FS_PORT = int(os.environ.get("FS_BOT_PORT", "9230"))

HERE = os.path.dirname(os.path.abspath(__file__))
FORWARD = os.path.join(HERE, "alert-forward.py")
WORK = tempfile.mkdtemp(prefix="yichen-dedupe-restart-")
DD = os.path.join(WORK, "dedupe.jsonl")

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
    def __init__(self, port):
        self.port = port
        self.hits = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.hits.append(1)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"code":0}')

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def count(self):
        return len(self.hits)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def page(starts):
    return {
        "receiver": "probe", "status": "firing", "version": "4",
        "alerts": [{
            "status": "firing",
            "labels": {"alertname": "RestartProbe", "application": "yichen-order-service"},
            "annotations": {"summary": "x"},
            "startsAt": starts,
            "endsAt": "0001-01-01T00:00:00Z",
        }],
        "groupLabels": {"alertname": "RestartProbe"},
        "commonLabels": {}, "commonAnnotations": {},
    }


LOG = os.path.join(WORK, "forward.log")


def start_forward(*args):
    log = open(LOG, "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, FORWARD, "--port", str(PORT),
                             "--feishu", f"http://127.0.0.1:{FS_PORT}/hook"] + list(args),
                            stdout=log, stderr=subprocess.STDOUT)
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/healthz", timeout=1) as resp:
                resp.read()
            return proc, log
        except Exception:
            time.sleep(0.2)
    proc.kill()
    raise RuntimeError("适配器没起来，看 " + LOG)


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
        return exc.code, {}


def log_text():
    try:
        with open(LOG, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def file_lines(path=DD):
    try:
        with open(path, encoding="utf-8") as f:
            return [ln for ln in f.read().splitlines() if ln.strip()]
    except OSError:
        return []


def restart(*args):
    """把进程换掉——这才叫"重启"，not 只是再推一次。"""
    proc, log = start_forward(*args)
    return proc, log


def main():
    print("重启之后还记不记得上次发过什么（去重表落盘）")
    for port in (PORT, FS_PORT):
        if not port_free(port):
            print(f"端口 {port} 被占用，先停掉占用者再跑")
            return 1

    bot = Bot(FS_PORT)
    try:
        # A 同一文件跨重启仍去重
        proc, log = restart("--dedupe-file", DD)
        try:
            s1, b1 = push(page("2026-12-22T10:00:00Z"))
            time.sleep(0.3)
            first = bot.count()
            lines_after_first = len(file_lines())
        finally:
            stop_forward(proc, log)
        proc, log = restart("--dedupe-file", DD)
        try:
            recovered = "恢复 1 条未过期" in log_text()
            s2, b2 = push(page("2026-12-22T10:00:00Z"))
            time.sleep(0.3)
            second = bot.count()
        finally:
            stop_forward(proc, log)
        check("A 同一页跨重启不再重发",
              s1 == 200 and b1.get("skipped") is None and first == 1 and lines_after_first == 1
              and s2 == 200 and "feishu" in str(b2.get("skipped")) and second == 1,
              f"进程 1 发 {first} 条（文件 {lines_after_first} 行），重启后跳过，仍是 {second} 条")
        check("B 启动日志报恢复了多少条", recovered,
              "日志里有「恢复 1 条未过期」")

        # C 重启后换 startsAt 照发，文件跟着长
        proc, log = restart("--dedupe-file", DD)
        try:
            s3, b3 = push(page("2026-12-22T10:05:00Z"))
            time.sleep(0.3)
            third = bot.count()
            lines_after_third = len(file_lines())
        finally:
            stop_forward(proc, log)
        check("C 不同的一页重启后照发，文件跟着长",
              s3 == 200 and b3.get("skipped") is None and third == 2 and lines_after_third == 2,
              f"飞书 {third} 条，文件 {lines_after_third} 行")

        # D 不配 --dedupe-file：行为跟以前一样，重启就忘
        bot.hits.clear()
        if os.path.exists(DD):
            os.remove(DD)
        proc, log = restart()
        try:
            push(page("2026-12-22T11:00:00Z"))
            time.sleep(0.3)
            before = bot.count()
        finally:
            stop_forward(proc, log)
        proc, log = restart()
        try:
            push(page("2026-12-22T11:00:00Z"))
            time.sleep(0.3)
            after = bot.count()
        finally:
            stop_forward(proc, log)
        check("D 不配文件时重启就忘（默认仍是内存表）",
              before == 1 and after == 2,
              f"重启前 {before} 条，重启后再推变 {after} 条——说明跨重启完全靠那个文件")

        # E 文件里的过期记录启动就丢，压缩后不留
        with open(DD, "w", encoding="utf-8") as f:
            f.write(json.dumps({"k": "stale", "t": time.time() - 600}) + "\n")
            f.write(json.dumps({"k": "fresh", "t": time.time() - 10}) + "\n")
        proc, log = restart("--dedupe-file", DD)
        try:
            text = log_text()
        finally:
            stop_forward(proc, log)
        check("E 启动丢掉过期键、压缩后只留有效的",
              "恢复 1 条未过期" in text and "压缩后写回 1 条" in text and len(file_lines()) == 1,
              f"日志：{text.splitlines()[0][:70]}；文件 {len(file_lines())} 行")

        # F 文件里有半行（写一半被杀）：跳过坏行，进程照常起来
        with open(DD, "w", encoding="utf-8") as f:
            f.write(json.dumps({"k": "fresh", "t": time.time() - 5}) + "\n")
            f.write('{"k": "broken\n')
        proc, log = restart("--dedupe-file", DD)
        try:
            s4, _ = push(page("2026-12-22T12:00:00Z"))
        finally:
            stop_forward(proc, log)
        check("F 半行坏数据不让进程起不来",
              "恢复 1 条未过期" in log_text() and s4 == 200,
              f"恢复 1 条、推送回 {s4}（坏行被跳过）")

        # G --dedupe-ttl 0：不读不写文件，连推两次就发两次
        if os.path.exists(DD):
            os.remove(DD)
        bot.hits.clear()
        proc, log = restart("--dedupe-file", DD, "--dedupe-ttl", "0")
        try:
            push(page("2026-08-22T13:00:00Z"))
            push(page("2026-08-22T13:00:00Z"))
            time.sleep(0.3)
            both = bot.count()
            exists = os.path.exists(DD)
            text = log_text()
        finally:
            stop_forward(proc, log)
        check("G 关掉去重时不读也不写文件",
              both == 2 and not exists and "去重文件" not in text,
              f"发了 {both} 条、文件存在={exists}、日志里没提去重文件")

        # H 落盘路径不可写：只丢"跨重启"，投递不能受影响
        bot.hits.clear()
        blocked = os.path.join(WORK, "no-such-dir", "x.jsonl")
        proc, log = restart("--dedupe-file", blocked)
        try:
            s5, b5 = push(page("2026-08-22T14:00:00Z"))
            s6, b6 = push(page("2026-08-22T14:00:00Z"))
            time.sleep(0.3)
            delivered = bot.count()
            text = log_text()
        finally:
            stop_forward(proc, log)
        check("H 落盘失败不影响投递（进程内去重仍在）",
              s5 == 200 and s6 == 200 and delivered == 1 and "去重文件写回失败" in text,
              f"回 {s5}/{s6}，飞书 {delivered} 条，日志有「去重文件写回失败」")
    finally:
        bot.close()

    # I 纯函数：load 丢过期跳坏行、compact 只留有效
    sys.path.insert(0, HERE)
    forward = importlib.import_module("alert-forward")
    now = 1_800_000_000.0
    probe = os.path.join(WORK, "unit.jsonl")
    with open(probe, "w", encoding="utf-8") as f:
        f.write(json.dumps({"k": "keep", "t": now - 30}) + "\n")
        f.write(json.dumps({"k": "old", "t": now - 900}) + "\n")
        f.write("not json\n")
        f.write(json.dumps({"no_key": 1}) + "\n")
        f.write("")
    table = forward.dedupe_load(probe, 300, now=now)
    written = forward.dedupe_compact(probe, table)
    check("I load 只留未过期的、compact 只写有效的",
          table == {"keep": now - 30} and written == 1
          and len([ln for ln in open(probe, encoding="utf-8").read().splitlines() if ln.strip()]) == 1,
          f"读到 {list(table)}，写回 {written} 行")
    check("J 空路径 / ttl 0 时 load 直接返回空",
          forward.dedupe_load("", 300, now=now) == {} and forward.dedupe_load(probe, 0, now=now) == {},
          "不读文件")

    print(f"\n{len(PASSED)}/{len(PASSED) + len(FAILED)} 通过")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    try:
        code = main()
    except Exception:
        import traceback

        traceback.print_exc()
        code = 2
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    sys.exit(code)
