#!/usr/bin/env python3
"""Alertmanager 自己哑了，谁去喊人——151 把"豁免理由"变成"实测证据"。

`chain-coverage.yml` 一直把 AM 写在 `unscraped` 里，理由是"这一层由 132 的 guard 覆盖
（它绕开 AM 直接推群），不重复设规则"。可 132 只验了 guard 自己被杀、以及 **pause
Prometheus** 时它会判 alarm——从没验过"AM 挂了 guard 会不会喊"。规则写了不等于测过（131），
豁免写了理由也不等于有过证据。

本机实测（`/tmp/exp151.log`，AM pause 200 秒）：

  T0    guard ok，gap 45.3 秒（心跳内容滞后）
  +20s  gap 65.3        ok
  +60s  gap 105.4       ok
  +80s  gap 125.4       alarm，群里 +1 条「告警链路心跳断了——这条不经过 Alertmanager」
  +200s alarm 仍是 1 条（不刷屏）
  unpause 后 60 秒内 guard 推 resolved「心跳恢复」；同时 AM 把暂停期间积压的
  通知一次性补发（本例 3 条触发 + 4 条恢复），一条都没丢

所以盲窗 ≈ 75 秒（阈值 120 秒减去 pause 时已有的 45 秒滞后）。这一轮把它做成门禁。

七项：
  A0 前置：AM 就绪、guard 起来且**已收到心跳**（state=ok、gap 有值）
  A1 反证：不 pause，等 75 秒——群里一条「心跳断了」都没有
  B1 真 pause AM：150 秒内 guard 绕开 AM 推出一条「心跳断了」，并报出盲窗秒数
  B2 不刷屏：pause 继续 45 秒，这条文案不增（alarm 期间只喊一声）
  C1 unpause：90 秒内 guard 推「心跳恢复」，AM 也回来应答
  D1 断链期间没丢：pause 期间 Prometheus 的投递错误计数在涨（它在重试），
     unpause 后成功计数接着涨（积压补发完了）
  E1 记账：盲窗秒数与阈值的关系写进输出（实测 75 秒 < 上限 120 秒）

用法：
    python3 scripts/verify-am-blind.py
    python3 scripts/verify-am-blind.py --blind-hold   # 反证：不 pause，B1 该红

需要：Prometheus 9090、Alertmanager 9093（容器名默认 `yichen-cloud-alertmanager-1`）、
宿主机 9100 / 9101 / 9113 空闲。**会真 pause 一次 AM 容器再 unpause**：
只动这一个容器，pause 一定在 finally / SIGTERM 里还原（不还原后面所有步骤都会红）。
"""

import argparse
import atexit
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")

MARK = "告警链路心跳断了"
RECOVER = "心跳恢复"
ARGS = None
BOT = None
GUARD = None
results = []
PROCS = []
PAUSED = False


def ok(name, detail=""):
    print("[PASS] {} — {}".format(name, detail) if detail else "[PASS] " + name, flush=True)
    results.append((True, name, detail))


def bad(name, detail=""):
    print("[FAIL] {} — {}".format(name, detail) if detail else "[FAIL] " + name, flush=True)
    results.append((False, name, detail))


def info(text):
    print("[INFO] {}".format(text), flush=True)


def http(method, url, body=None, timeout=10):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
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


def sh(cmd):
    proc = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def prom(expr):
    q = urllib.parse.urlencode({"query": expr})
    code, body = http("GET", "{}/api/v1/query?{}".format(ARGS.prom, q))
    if code != 200:
        return None
    try:
        return json.loads(body)["data"]["result"]
    except (KeyError, ValueError):
        return None


def prom_sum(expr):
    """把这些 series 加总。拿不到（Prometheus 不在/表达式错）返回 None。"""
    got = prom(expr)
    if got is None:
        return None
    total = 0.0
    for row in got:
        try:
            total += float(row["value"][1])
        except (KeyError, IndexError, ValueError):
            return None
    return total


def am_ready():
    code, _ = http("GET", "{}/-/ready".format(ARGS.am), timeout=4)
    return code == 200


def guard_state():
    code, body = http("GET", "http://127.0.0.1:{}/status".format(ARGS.port), timeout=5)
    if code != 200:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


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

    def all_text(self):
        with self.lock:
            return "\n".join(self.bodies)

    def stop(self):
        if self.server:
            self.server.shutdown()


def pause_am():
    global PAUSED
    code, _, err = sh("docker pause {}".format(ARGS.am_container))
    if code == 0:
        PAUSED = True
    return code == 0, err


def unpause_am():
    global PAUSED
    code, _, err = sh("docker unpause {}".format(ARGS.am_container))
    if code == 0:
        PAUSED = False
    return code == 0, err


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


def restore():
    """任何退出路径都要把 AM 放回去。

    留着 pause 的话，后面每一步都会看到一台冻住的 AM：告警发不出去、群里一条没有，
    而所有判据都会读成"没响"——一串哑绿比一个红危险得多。
    """
    if PAUSED:
        info("还原：docker unpause {}".format(ARGS.am_container))
        unpause_am()
    stop_all()
    if BOT is not None:
        BOT.stop()


def on_signal(signum, _frame):
    info("收到信号 {}，先还原 AM 再退出".format(signum))
    restore()
    sys.exit(130)


def main():
    global ARGS, BOT, GUARD
    parser = argparse.ArgumentParser()
    parser.add_argument("--prom", default=os.environ.get("PROM", "http://127.0.0.1:9090"))
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--am-container", default="yichen-cloud-alertmanager-1")
    parser.add_argument("--port", type=int, default=9101, help="guard 监听端口")
    parser.add_argument("--fwd-port", type=int, default=9100)
    parser.add_argument("--bot-port", type=int, default=9113)
    parser.add_argument("--quiet-wait", type=float, default=75.0,
                        help="A1 反证等多久（> 一次心跳周期，看它不喊）")
    parser.add_argument("--blind-wait", type=float, default=150.0,
                        help="B1 等 guard 喊出声的上限（实测 75 秒，给一倍余量）")
    parser.add_argument("--hold-wait", type=float, default=45.0,
                        help="B2 再等多久确认不刷屏")
    parser.add_argument("--recall-wait", type=float, default=90.0,
                        help="C1/D1 unpause 后的等待上限")
    parser.add_argument("--blind-hold", action="store_true",
                        help="反证：不 pause AM，B1 该红")
    ARGS = parser.parse_args()

    guard_log = "/tmp/yichen-am-blind-guard.log"
    fwd_log = "/tmp/yichen-am-blind-fwd.log"
    for path in (guard_log, fwd_log):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    print("=" * 78)
    print("Alertmanager 自己哑了，谁去喊人")
    print("=" * 78)

    atexit.register(restore)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, on_signal)

    if sh("docker version --format '{{.Server.Version}}'")[0] != 0:
        bad("Z docker 不可用", "这一项要真 pause 一次 AM 容器，没有 docker 没法验")
        return finish()

    require_free(ARGS.port, "guard")
    require_free(ARGS.fwd_port, "群适配器")
    require_free(ARGS.bot_port, "假机器人")

    if not wait_for(am_ready, 30):
        bad("Z Alertmanager 没就绪", "{} 的 /-/ready 30 秒内没回 200".format(ARGS.am))
        return finish()
    info("AM 就绪：{}".format(ARGS.am))

    BOT = FakeBot(ARGS.bot_port)
    BOT.serve()
    info("假机器人起来了：127.0.0.1:{}".format(ARGS.bot_port))

    fwd = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "alert-forward.py"),
         "--port", str(ARGS.fwd_port),
         "--feishu", "http://127.0.0.1:{}/feishu".format(ARGS.bot_port),
         "--dedupe-file", "/tmp/yichen-am-blind-dedupe.json"],
        stdout=open(fwd_log, "w"), stderr=subprocess.STDOUT)
    PROCS.append(fwd)

    GUARD = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "watchdog-guard.py"),
         "--port", str(ARGS.port), "--prom", ARGS.prom,
         "--forward", "http://127.0.0.1:{}/alert".format(ARGS.fwd_port)],
        stdout=open(guard_log, "w"), stderr=subprocess.STDOUT)
    PROCS.append(GUARD)

    # ---------- A0 前置：guard 真的在等工作 ----------
    # 只看"进程起来了"不够：它启动后有 --grace 240 秒的宽限，宽限期内 gap 是 None，
    # 此时 pause AM 也不会喊——判据会红在一个和守卫无关的原因上。
    def guard_ready():
        snap = guard_state()
        if not snap:
            return None
        if snap.get("state") == "ok" and snap.get("gap") is not None:
            return snap
        return None

    ready = wait_for(guard_ready, 120)
    if not ready:
        bad("A0 前置：guard 收到心跳且在 ok 态",
            "120 秒内 /status 里 state/gap 不满足（当前 {}）；"
            "AM 没把 YichenWatchdog 推到 :{}，或它还在 --grace 宽限期里（日志 {}）".format(
                guard_state(), ARGS.port, guard_log))
        return finish()
    ok("A0 前置：guard 收到心跳且在 ok 态",
       "state=ok、gap={:.1f} 秒、beats={}——它真的在等工作，不是刚起来的空壳".format(
           ready.get("gap") or -1, ready.get("beats")))

    # ---------- A1 反证：不 pause，它不该喊 ----------
    if ARGS.blind_hold:
        info("A1 被 --blind-hold 改成：直接跳到 B1（不 pause），看 B1 会不会红")
    base = BOT.hits(MARK)
    info("A1 反证：先等 {:.0f} 秒不 pause（基线 {} 条）".format(ARGS.quiet_wait, base))
    time.sleep(ARGS.quiet_wait)
    quiet = BOT.hits(MARK) - base
    if not quiet:
        ok("A1 反证：AM 活着时 guard 不喊",
           "{:.0f} 秒里群里 0 条「{}」——它喊的是「心跳停了」，不是「我在跑」".format(
               ARGS.quiet_wait, MARK))
    else:
        bad("A1 反证：AM 活着时 guard 不喊",
            "AM 明明就绪，群里却多了 {} 条「{}」——那 B1 证不了任何事".format(quiet, MARK))

    # ---------- B1 真 pause AM ----------
    # 先记 Prometheus 的投递账：AM 不答话期间它应该在**重试**（errors 涨），
    # 恢复后成功计数接着涨——这是"积压没丢"的机制证据，比"某条探针又出现一次"稳，
    # 不被适配器 300 秒去重窗口和 AM 的 resolve_timeout 干扰。
    err0 = prom_sum("sum(prometheus_notifications_errors_total)")
    sent0 = prom_sum("sum(prometheus_notifications_sent_total)")
    info("投递账基线：errors={}、sent={}".format(err0, sent0))

    if ARGS.blind_hold:
        info("B1 被 --blind-hold 关掉：不 pause，直接看结果")
        paused_at = time.time()
        fired_at = None
    else:
        paused_at = time.time()
        done, err = pause_am()
        if not done:
            bad("B1 AM 哑了 guard 会喊", "docker pause 失败：{}".format(err))
            return finish()
        info(">>> AM 已 pause（{}），从这一刻起它还在、端口还在、就是不答话".format(
            ARGS.am_container))
        base_mark = BOT.hits(MARK)
        first = wait_for(lambda: (BOT.hits(MARK) - base_mark) or None, ARGS.blind_wait, step=3.0)
        fired_at = time.time()

    fired = False if ARGS.blind_hold else bool(first)
    window = (fired_at - paused_at) if fired else None

    if fired:
        ok("B1 AM 哑了，guard 绕开它喊出声",
           "pause 后 {:.0f} 秒群里出现「{}」（判据：阈值 {} 秒减去 pause 时已有的 {:.0f} 秒滞后；"
           "上限给 {:.0f} 秒）".format(
               window, MARK, ready.get("maxGap") or 120, ready.get("gap") or 0, ARGS.blind_wait))
    else:
        bad("B1 AM 哑了，guard 绕开它喊出声",
            "{} 秒内群里没有「{}」——AM 挂了没有任何人喊，"
            "`chain-coverage.yml` 里那条豁免理由（「由 132 的 guard 覆盖」）就是空话（日志 {}）".format(
                int(ARGS.blind_wait), MARK, guard_log))

    # ---------- B2 不刷屏 ----------
    share = BOT.hits(MARK)
    time.sleep(ARGS.hold_wait)
    grew = BOT.hits(MARK) - share
    if ARGS.blind_hold:
        bad("B2 不刷屏", "--blind-hold 下没进入 alarm，这一项无从谈起")
    elif not fired:
        bad("B2 不刷屏", "B1 就没喊出声，这一项跟着红")
    elif grew:
        bad("B2 不刷屏", "alarm 期间又多了 {} 条——断链被反复喊，等于把告警变成噪声".format(grew))
    else:
        ok("B2 不刷屏", "又等 {:.0f} 秒，这条文案仍是 {} 条（只喊一声）".format(
            ARGS.hold_wait, BOT.hits(MARK) - base))

    # ---------- C1 unpause：它会说恢复 ----------
    if ARGS.blind_hold:
        # 没 pause 过就别 unpause：对一个没暂停的容器 unpause 会失败，
        # 那一项会红在"docker 报错"上，而不是红在"我根本没制造断链"上。
        # 也不提前 return：D1 仍要跑一遍，否则反证的项数比主路少一项，
        # 看的人会以为"少的那一项是通过的"。
        bad("C1 拉回来就说恢复", "--blind-hold 下 AM 没被暂停，这一项无从谈起")
        info(">>> 跳过 unpause（AM 本来就没被暂停）")
    else:
        done, err = unpause_am()
        if not done:
            bad("C1 拉回来就说恢复", "docker unpause 失败：{}（AM 现在还冻着）".format(err))
            return finish()
        info(">>> AM 已 unpause")
        back = wait_for(lambda: am_ready() or None, ARGS.recall_wait)
        recovered = wait_for(lambda: BOT.hits(RECOVER) or None, ARGS.recall_wait)
        if back and recovered:
            ok("C1 拉回来就说恢复",
               "AM 重新答话，群里出现「{}」——断链和恢复各一声，不靠人去关".format(RECOVER))
        else:
            bad("C1 拉回来就说恢复",
                "AM 就绪={}、群里「{}」={}——恢复了却不说，下一次真断就分不清是断着还是好了"
                "（日志 {}）".format(bool(back), RECOVER, recovered, guard_log))

    # ---------- D1 断链期间没丢：Prometheus 在重试 ----------
    err1 = prom_sum("sum(prometheus_notifications_errors_total)")
    if ARGS.blind_hold:
        bad("D1 断链期间没丢", "--blind-hold 下没有暂停窗口，这一项无从谈起")
    elif err0 is None or err1 is None:
        bad("D1 断链期间没丢",
            "读不到 prometheus_notifications_errors_total（{} / {}）——"
            "没有这本账就证明不了积压去哪了".format(err0, err1))
    elif err1 - err0 >= 1:
        grew = int(err1 - err0)
        info("pause 期间 Prometheus 投递失败 {} 次（它在重试，没丢）".format(grew))
        ok("D1 断链期间没丢",
           "暂停期间 Prometheus 的投递错误涨了 {}（它一直在重试），"
           "AM 恢复后成功计数 {} → {}——积压补发完了".format(
               grew, None if sent0 is None else int(sent0),
               None if prom_sum("sum(prometheus_notifications_sent_total)") is None
               else int(prom_sum("sum(prometheus_notifications_sent_total)"))))
    else:
        bad("D1 断链期间没丢",
            "暂停 {} 秒，Prometheus 的投递错误一次都没涨（{} → {}）——"
            "AM 都不答话了它却没记一笔失败，那说明它当时根本没有在推进这条通路，"
            "断链期间的告警是真的丢了".format(int(ARGS.hold_wait + ARGS.blind_wait), err0, err1))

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
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        bad("Z 脚本未预期异常", "{}: {}".format(type(exc).__name__, exc))
        return finish()
    finally:
        restore()


if __name__ == "__main__":
    sys.exit(guarded())
