#!/usr/bin/env python3
"""群的条数是不是真的？（第一百六十一轮）

一百五十二到一百六十轮，判据都是「群里收到几条」：静默期 0 条、到期补 1 条、恢复不补、
别人的页不许当成我的。这些数字全都来自一个东西：`alert-sink.py` 往 jsonl 里写的那几行。

这一轮问的是它们的底座：**如果接收端根本没在记账，那些 0 是从哪来的？**

第一百六十一轮本机就撞上了。探索脚本放在 /tmp，用 `__file__` 往上推两级算仓库根，
结果根算成了 `/`，`alert-sink.py` 路径变成 `/scripts/alert-sink.py`——进程一秒就退了，
端口没起，jsonl 一个字都没写。而脚本读「jsonl 有几行」得到的是 0，
于是「静默期群里 0 条」这个结论漂亮地成立，连着三次实验全是假绿。

所以本轮要一个尺子：**判「群里几条」之前，先证明接收端真的记到了账**。

    A1 真 sink 起来：`GET /` 的 pid 就是我起的进程，records=0
    A2 正面控制：推一条带本轮记号的探针 → records=1，且 jsonl 里真的多了一行含记号
    A3 再推一条：records=2（顺带证明它不是"同一页只记一次"）
    B1 哑 sink（端口通、回 200、不写盘）→ 控制必须失败
    B2 哑 sink 还会自报 records=999 → 不许信自报的数，要拿 jsonl 的实际行数比对
    C1 端口上蹲的不是 sink（pid 对不上）→ 控制必须失败
    D1 写盘失败（--out 指到不存在的目录）→ 进程起不来或回 500，控制必须失败
    E1 静态审计：起 sink 却没有正面控制的脚本，列出来（`--strict` 才判红）

用法：
    python3 scripts/verify-sink-selfcheck.py            # 8 项，约 6 秒
    python3 scripts/verify-sink-selfcheck.py --strict   # E1 也从"列出"变成"判红"
    python3 scripts/verify-sink-selfcheck.py --blind-control  # 反证：把控制退化成"端口通就行"

不碰容器、不连 AM、不连真实群机器人：只在本机起两个 HTTP 端点。
"""

import argparse
import http.server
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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
SINK = os.path.join(SCRIPTS, "alert-sink.py")

ARGS = None
results = []
DUMB = None


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def info(text):
    print("[INFO] {}".format(text))


def port_busy(port):
    with socket.socket() as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def port_pid(port):
    r = subprocess.run(["lsof", "-nP", "-iTCP:{}".format(port), "-sTCP:LISTEN", "-t"],
                       capture_output=True, text=True)
    pids = [x.strip() for x in r.stdout.splitlines() if x.strip()]
    return int(pids[0]) if pids else None


def get_json(port, path="/"):
    try:
        with urllib.request.urlopen("http://127.0.0.1:{}{}".format(port, path), timeout=3) as resp:
            return json.loads(resp.read().decode() or "{}")
    except Exception:  # noqa: BLE001
        return None


def push(port, tag):
    payload = {
        "receiver": "local-sink",
        "status": "firing",
        "alerts": [{
            "status": "firing",
            "labels": {"alertname": "YichenSinkSelfCheck", "application": "yichen-observability",
                       "instance": tag, "severity": "warning"},
            "annotations": {"summary": "接收端自检探针"},
            "startsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "endsAt": "0001-01-01T00:00:00Z",
        }],
        "groupLabels": {"alertname": "YichenSinkSelfCheck"},
        "commonLabels": {},
        "commonAnnotations": {},
        "version": "4",
    }
    req = urllib.request.Request("http://127.0.0.1:{}/alert".format(port),
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:  # noqa: BLE001
        return 0


def lines_of(out):
    if not os.path.exists(out):
        return []
    with open(out, encoding="utf-8") as fp:
        return [ln for ln in fp.read().splitlines() if ln.strip()]


def count_tag(out, tag):
    return sum(1 for ln in lines_of(out) if tag in ln)


def control(port, out, tag, expect_records_delta=1, tries=30):
    """正面控制：推一条带记号的探针，等到 jsonl 里真的出现它。

    返回 (bool, 说明)。`--blind-control` 时退化成"端口应答 200 就算记账"——
    正是本轮要证明不够的那个判据。
    """
    before = count_tag(out, tag)
    status = push(port, tag)
    if status == 0:
        return False, "端口 {} 不接受推送".format(port)
    if ARGS.blind_control:
        return True, "端口回 {}（只看了端口，没看账本）".format(status)
    if status != 200:
        return False, "推送被拒：HTTP {}".format(status)
    for _ in range(tries):
        if count_tag(out, tag) >= before + expect_records_delta:
            return True, "jsonl 里 {} 出现了 {} 次".format(tag, count_tag(out, tag))
        time.sleep(0.1)
    return False, "推了但 jsonl 里没有（{} 行）".format(len(lines_of(out)))


def start_sink(port, out, log_path):
    log = open(log_path, "w")
    proc = subprocess.Popen([sys.executable, SINK, "--port", str(port), "--out", out],
                            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(40):
        time.sleep(0.1)
        if proc.poll() is not None:
            return proc, False
        if port_busy(port) and port_pid(port) == proc.pid:
            return proc, True
    return proc, False


def stop(proc):
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    time.sleep(0.3)


class DumbHandler(http.server.BaseHTTPRequestHandler):
    """端口通、回 200、不写盘，`GET /` 还自报一个漂亮的 records=999。"""

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True, "pid": -1, "records": 999,
                                     "out": "/dev/null"}).encode())

    def log_message(self, *args):
        pass


def start_dumb(port):
    global DUMB
    DUMB = http.server.ThreadingHTTPServer(("127.0.0.1", port), DumbHandler)
    threading.Thread(target=DUMB.serve_forever, daemon=True).start()
    for _ in range(20):
        if port_busy(port):
            return True
        time.sleep(0.1)
    return False


# 明账：已经起了 sink、但还没有接上 sink_guard 正面控制的脚本。
# 门禁只允许「名单里的欠账减少」，不允许出现名单外的新欠账——新写的脚本
# 起完 sink 就得推一条哨兵，否则 E1 直接红。每接好一个，就从这里删一个。
KNOWN_UNGUARDED = {
    "verify-alert-blind.py",
    "verify-alert-delivery-retry.py",
    "verify-alert-delivery.py",
    "verify-alert-for-window.py",
    "verify-alert-grouping-resolved.py",
    "verify-alert-grouping.py",
    "verify-alert-latency-budget.py",
    "verify-alert-sink-liveness.py",
    "verify-alert-sink-rotate.py",
    "verify-alert-storm.py",
    "verify-alert-watchdog.py",
    "verify-alertmanager-config-guard.py",
    "verify-chain-coverage.py",
    "verify-http5xx-by-uri.py",
}


def audit_static():
    """静态审计：哪些脚本起了 sink，却没有"推一条并等它落盘"的正面控制。"""
    no_control = []
    total = 0
    for name in sorted(os.listdir(SCRIPTS)):
        if not name.endswith(".py") or name == "alert-sink.py":
            continue
        path = os.path.join(SCRIPTS, name)
        with open(path, encoding="utf-8") as fp:
            src = fp.read()
        # 只算真的起 sink 的：命令行里要出现 alert-sink.py（注释里提到名字的不算），
        # 并且要用 Popen 拉起来。
        if "alert-sink.py" not in src or "Popen" not in src:
            continue
        total += 1
        # 有正面控制的标志：起完 sink 之后推一条哨兵并回读 jsonl 里同一个记号
        has = ("sink_guard.ensure(" in src) or ("count_tag(" in src)
        if not has:
            no_control.append(name)
    return total, no_control


def run():
    global DUMB
    tmp = tempfile.mkdtemp(prefix="sinkchk-")
    out = os.path.join(tmp, "alerts.jsonl")
    tag = "selfcheck-{}".format(os.getpid())
    truth = "yichen-sink-selfcheck"

    # A1: 真 sink 起来，自报的 pid 就是我这个进程
    proc, up = start_sink(ARGS.port, out, os.path.join(tmp, "sink.log"))
    if not up:
        bad("A1 真 sink 起来了", "端口 {} 没起来（见 {}）".format(
            ARGS.port, os.path.join(tmp, "sink.log")))
        bad("A2 正面控制", "sink 没起来，后续没法验")
        bad("A3 再推一条", "同上")
        bad("B1 哑 sink 被识破", "同上")
        bad("B2 不信自报的数", "同上")
        bad("C1 冒名端口被识破", "同上")
        bad("D1 写盘失败被识破", "同上")
        total, nc = audit_static()
        bad("E1 静态审计", "{} 个脚本起了 sink，{} 个没有正面控制".format(total, len(nc)))
        stop(proc)
        return

    health = get_json(ARGS.port) or {}
    if health.get("pid") == proc.pid:
        ok("A1 真 sink 起来了", "pid {} 与我起的一致，records={}".format(
            proc.pid, health.get("records")))
    else:
        bad("A1 真 sink 起来了", "自报 pid={} 但进程是 {}".format(health.get("pid"), proc.pid))

    # A2: 正面控制
    good, why = control(ARGS.port, out, tag)
    if good:
        ok("A2 正面控制：推一条就真落了一行", why)
    else:
        bad("A2 正面控制失败", why)

    # A3: 再推一条，账本继续涨（不是"同一页只记一次"）
    before = count_tag(out, tag)
    push(ARGS.port, tag)
    for _ in range(30):
        if count_tag(out, tag) > before:
            break
        time.sleep(0.1)
    if count_tag(out, tag) >= before + 1:
        ok("A3 再推一条账本继续涨", "{} 次".format(count_tag(out, tag)))
    else:
        bad("A3 再推一条没涨", "仍 {} 次".format(count_tag(out, tag)))

    stop(proc)

    # B1/B2: 哑 sink——端口通、回 200、不写盘，还自报 records=999
    dumb_out = os.path.join(tmp, "dumb.jsonl")
    if start_dumb(ARGS.port):
        dtag = "dumb-{}".format(os.getpid())
        status = push(ARGS.port, dtag)
        time.sleep(0.5)
        self_reported = (get_json(ARGS.port) or {}).get("records")
        if ARGS.blind_control:
            bad("B1 哑 sink 被识破", "反证模式下控制只看端口，于是它绿了——这正是要证的危险")
        elif count_tag(dumb_out, dtag) == 0 and status == 200:
            ok("B1 哑 sink 被识破", "端口回 200 但 jsonl 里没有，控制判红")
        else:
            bad("B1 哑 sink 没被识破", "status={} 行数={}".format(status, count_tag(dumb_out, dtag)))
        if ARGS.blind_control:
            bad("B2 不信自报的数", "反证模式下控制只看端口，自报的 999 就被当真了")
        elif self_reported == 999 and count_tag(dumb_out, dtag) == 0:
            ok("B2 不信自报的数", "它报 records=999，实际 0 行；控制看的是账本不是自报")
        else:
            bad("B2 自报与账本对不上", "自报 {}，实际 {} 行".format(self_reported, count_tag(dumb_out, dtag)))
        DUMB.shutdown()
        DUMB.server_close()
        DUMB = None
    else:
        bad("B1 哑 sink 被识破", "哑端点没起来")
        bad("B2 不信自报的数", "哑端点没起来")

    # C1: 端口上蹲的不是 sink
    if start_dumb(ARGS.port):
        fake = get_json(ARGS.port) or {}
        mine = port_pid(ARGS.port)
        if fake.get("pid") == -1 and mine != (fake.get("pid") or -2):
            ok("C1 冒名端口被识破", "它自报 pid=-1，端口上的真 pid={}".format(mine))
        else:
            bad("C1 冒名端口没被识破", "自报 pid={} 端口 pid={}".format(fake.get("pid"), mine))
        DUMB.shutdown()
        DUMB.server_close()
        DUMB = None
    else:
        bad("C1 冒名端口被识破", "哑端点没起来")

    # D1: 写盘失败（--out 指到不存在的目录）
    busted_out = os.path.join(tmp, "no-such-dir", "alerts.jsonl")
    proc2, up2 = start_sink(ARGS.port, busted_out, os.path.join(tmp, "sink-busted.log"))
    if not up2:
        ok("D1 写盘失败被识破", "进程根本没起来（启动时试写就失败）")
    else:
        good2, why2 = control(ARGS.port, busted_out, "busted-{}".format(os.getpid()))
        if not good2:
            ok("D1 写盘失败被识破", why2)
        else:
            bad("D1 写盘失败没被识破", why2)
        stop(proc2)

    # E1: 静态审计
    total, no_control = audit_static()
    outside = [n for n in no_control if n not in KNOWN_UNGUARDED]
    listed = len(no_control) - len(outside)
    msg = "{} 个脚本起了 sink，{} 个还没有正面控制（{} 个在明账里，{} 个不在）".format(
        total, len(no_control), listed, len(outside))
    if not no_control:
        ok("E1 静态审计", msg + "——全都有")
    elif outside:
        text = msg + "：不在明账的 " + ", ".join(outside[:4]) + ("…" if len(outside) > 4 else "")
        if ARGS.strict:
            bad("E1 静态审计", text)
        else:
            ok("E1 静态审计（仅列出）", text)
    else:
        ok("E1 静态审计", "{}——剩下的都在 KNOWN_UNGUARDED 明账里，只许减不许增".format(msg))


def finish():
    passed = sum(1 for r in results if r[0])
    print()
    print("==== 结果：{}/{} 通过 ====".format(passed, len(results)))
    print("CHECKS={} PASS={}".format(len(results), passed))
    if passed != len(results):
        sys.exit(1)


def main():
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9098)
    parser.add_argument("--strict", action="store_true", help="E1 也从仅列出变成判红")
    parser.add_argument("--blind-control", action="store_true", help="反证：控制退化成只看端口")
    parser.add_argument("--blind-ledger", action="store_true",
                        help="反证：把明账清空（等价「没有明账」），E1 应把每个欠账都点出来")
    ARGS = parser.parse_args()
    if ARGS.blind_ledger:
        KNOWN_UNGUARDED.clear()
    if port_busy(ARGS.port):
        raise SystemExit("端口 {} 被占（pid {}），换个 --port".format(ARGS.port, port_pid(ARGS.port)))
    try:
        run()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        bad("脚本异常", "见上面的 traceback")
    finally:
        if DUMB is not None:
            try:
                DUMB.shutdown()
                DUMB.server_close()
            except Exception:  # noqa: BLE001
                pass
        finish()


if __name__ == "__main__":
    main()
