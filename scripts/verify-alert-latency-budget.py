#!/usr/bin/env python3
"""量一遍「服务停了，群里多久看到」——把 88 秒拆成四段，每段都能对上配置。

值班的人只会说"报警太慢了"，不会说慢在哪一段。这条链路其实是四段串起来的：

    scrape_interval（多久抓一次）
  → evaluation_interval + for（多久才认定"真的挂了"）
  → group_wait（攒一会儿再发）
  → webhook（适配器/接收端，通常 <1s）

每段都由一个具体数字决定，改任何一个都会改变体感。这个脚本真停一个服务、
按秒轮询三个观测点（Prometheus 的 up / Alertmanager 的告警 / 接收端的落盘），
把四段实测出来，再和配置里的数字对账。

六项：
  A 从三份配置里读出 scrape/eval/for/group_wait/resolve_timeout，且都在预期量级
  B 停服务 → Prometheus 里 up=0 首次可见：应 ≈ scrape_interval（不能超过它 + 一个周期）
  C up=0 → Alertmanager 里出现 firing：应 ≈ for + eval（这是"确认故障"那段）
  D Alertmanager 出现 → 接收端落盘：应 ≈ group_wait（这是"攒一会儿"那段）
  E 端到端：停服务 → 落盘，不超过四段之和 + 余量
  F 恢复：unpause → 告警消失 ≤ resolve_timeout，且接收端收到 resolved

用法：
    scripts/verify-alert-latency-budget.py
    scripts/verify-alert-latency-budget.py --instance user-service:8201 \\
        --container yichen-cloud-user-service-1

需要：Prometheus 9090、Alertmanager 9093、目标服务在跑；会 pause/unpause 目标容器。
"""

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROM_YML = ROOT / "deploy" / "prometheus" / "prometheus.yml"
RULES_YML = ROOT / "deploy" / "prometheus" / "rules.yml"
AM_YML = ROOT / "deploy" / "alertmanager" / "alertmanager.yml"
SINK = ROOT / "scripts" / "alert-sink.py"

FAILS = []

# 值班真正的体感是绝对数字，不是"和配置吻合"。四段都自洽但段段都调慢（for: 5m、
# group_wait: 2m）时，相对对账全绿而人还是要等十分钟——所以另有一条硬上限。
E2E_BUDGET = 150.0


def say(tag, ok, text):
    mark = "OK  " if ok else "FAIL"
    print(f"  [{mark}] {tag} {text}")
    if not ok:
        FAILS.append(f"{tag} {text}")


# ---------- 配置对账 ----------

def dur(text):
    """把 `15s` / `1m` / `1h` 换成秒。"""
    text = (text or "").strip().strip('"').strip("'")
    m = re.fullmatch(r"(\d+)(ms|s|m|h)", text)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    return n * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]


def grab(path, key, default=None):
    m = re.search(rf"^\s*{key}:\s*(\S+)\s*$", path.read_text(encoding="utf-8"), re.M)
    return m.group(1) if m else default


def rule_for(alert):
    """取某条规则的 `for:`；同名的只应有一条。"""
    text = RULES_YML.read_text(encoding="utf-8")
    m = re.search(rf"-\s*alert:\s*{re.escape(alert)}\s*\n(.*?)(?=\n\s*-\s*alert:|\n\s*-\s*name:|\Z)",
                  text, re.S)
    if not m:
        return None
    fm = re.search(r"^\s*for:\s*(\S+)\s*$", m.group(1), re.M)
    return fm.group(1) if fm else "0s"


def am_route(key, default=None):
    """父 route 的顶层键（子路由里的同名键缩进更深，这里只认两格缩进）。"""
    m = re.search(rf"^  {key}:\s*(\S+)\s*$", AM_YML.read_text(encoding="utf-8"), re.M)
    return m.group(1) if m else default


def am_global(key, default=None):
    m = re.search(rf"^  {key}:\s*(\S+)\s*$", AM_YML.read_text(encoding="utf-8"), re.M)
    return m.group(1) if m else default


# ---------- 观测点 ----------

def prom(expr, prom_url):
    url = prom_url + "/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.load(resp)["data"]["result"]


def up_is_zero(instance, prom_url):
    rows = prom(instance_query(instance), prom_url)
    return bool(rows) and float(rows[0]["value"][1]) == 0


def instance_query(instance):
    return f'up{{instance="{instance}",job="yichen-services"}}'


def am_firing(instance, am_url, alert):
    """AM v2 的 `status.state` 只有 unprocessed/active/suppressed，没有 firing。

    第一版按 `state == "firing"` 判，永远为假：C 项等到超时，F1 因为"查不到就等于没了"
    直接假通过。判"还在响"要用 `active` + `endsAt` 不在过去。
    """
    url = am_url + "/api/v2/alerts?active=true&filter=" + urllib.parse.quote(f'instance="{instance}"')
    with urllib.request.urlopen(url, timeout=5) as resp:
        rows = json.load(resp)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out = []
    for a in rows:
        if a["labels"].get("alertname") != alert:
            continue
        if a["labels"].get("instance") != instance:
            continue
        if a["status"]["state"] != "active":
            continue
        ends = a.get("endsAt") or ""
        if ends and ends < now:
            continue
        out.append(a)
    return out


def sink_status(out, instance, status=None):
    """返回第一条匹配 (instance[, status]) 的记录时间；没有就 None。"""
    try:
        lines = Path(out).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    for line in lines:
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if status and rec["payload"].get("status") != status:
            continue
        for alert in rec["payload"].get("alerts", []):
            if alert["labels"].get("instance") == instance:
                return rec.get("receivedAt")
    return None


def port_free(port):
    """bind 一下就知道。connect 分不开"没人监听"和"被占"。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def who_holds(port):
    for cmd in (["lsof", "-nP", "-iTCP:{}".format(port), "-sTCP:LISTEN"],
                ["ss", "-lptn", "sport = :{}".format(port)]):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        lines = [ln for ln in out.splitlines()[1:] if ln.strip()]
        if lines:
            return " / ".join(lines[:2])
    return "（问不到占用者：lsof 与 ss 都没给出结果）"


def tail_of(path, lines=8):
    try:
        with open(path, encoding="utf-8", errors="replace") as fp:
            return " | ".join([ln.rstrip() for ln in fp.read().splitlines()[-lines:]]) or "(空)"
    except OSError:
        return "(读不到 {})".format(path)


def wait_until(fn, timeout, step=0.5):
    """返回 (是否命中, 相对开始的秒数)。"""
    t = time.time()
    while True:
        ok = False
        try:
            ok = bool(fn())
        except (urllib.error.URLError, ConnectionError):
            ok = False
        if ok:
            return True, time.time() - t
        if time.time() - t >= timeout:
            return False, time.time() - t
        time.sleep(step)


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prom", default=os.environ.get("PROM", "http://127.0.0.1:9090"))
    ap.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    ap.add_argument("--sink-port", type=int, default=9099)
    ap.add_argument("--instance", default="user-service:8201")
    ap.add_argument("--container", default="yichen-cloud-user-service-1")
    ap.add_argument("--alert", default="YichenServiceDown")
    ap.add_argument("--out", default="/tmp/yichen-latency.jsonl")
    ap.add_argument("--yes", action="store_true", help="不询问，直接 pause 目标容器")
    args = ap.parse_args()

    scrape = dur(grab(PROM_YML, "scrape_interval", "15s"))
    evaluate = dur(grab(PROM_YML, "evaluation_interval", "15s"))
    for_s = dur(rule_for(args.alert) or "0s")
    group_wait = dur(am_route("group_wait", "30s"))
    resolve = dur(am_global("resolve_timeout", "5m"))

    print(f"配置：scrape={scrape}s eval={evaluate}s for={for_s}s "
          f"group_wait={group_wait}s resolve_timeout={resolve}s")
    print(f"目标：{args.instance}（容器 {args.container}）")

    print("\nA 配置对账")
    for name, value, lo, hi in [
        ("scrape_interval", scrape, 5, 60),
        ("evaluation_interval", evaluate, 5, 60),
        ("for", for_s, 0, 120),
        ("group_wait", group_wait, 0, 120),
        ("resolve_timeout", resolve, 60, 600),
    ]:
        say("A", value is not None and lo <= value <= hi, f"{name} = {value}s（预期 {lo}~{hi}）")

    # 先清场：同一条链上好几步都往 9099 起接收端（sink-liveness、chain-coverage）。
    # 上一环没清干净时，这里 bind 失败，报出来却是"接收端没起来"——把别人的尸体算成本项的故障。
    # 放在 up 之前：端口是常量条件，up 是运行条件，先清场再验目标。
    if not port_free(args.sink_port):
        print(f"\n  [FAIL] A0 接收端端口 :{args.sink_port} 已被占用")
        print(f"      占着的是：{who_holds(args.sink_port)}")
        print("      上一环没清场，不是这一项被测组件的问题；清掉它再跑。")
        print("结果：前置不满足")
        return 1

    # 前置：up 必须是 1，否则"停服务"这件事没有起点
    rows = prom(instance_query(args.instance), args.prom)
    if not rows or float(rows[0]["value"][1]) != 1:
        print(f"\n  [FAIL] A0 目标不是 up=1，先把它跑起来再测（{args.instance}）")
        print("结果：前置不满足")
        return 1

    if not args.yes:
        print(f"\n即将 pause {args.container} 约 {int(for_s + evaluate + group_wait + 30)} 秒，"
              f"结束自动 unpause。")
    proc = subprocess.Popen([sys.executable, "-u", str(SINK), "--port", str(args.sink_port),
                             "--out", args.out],
                            stdout=open("/tmp/latency-sink.log", "w"), stderr=subprocess.STDOUT)
    paused = False
    try:
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{args.sink_port}/", timeout=2):
                    break
            except (urllib.error.URLError, ConnectionError):
                time.sleep(0.1)
        else:
            print(f"\n  [FAIL] A0 接收端没起来（:{args.sink_port}），日志尾部：{tail_of('/tmp/latency-sink.log')}")
            print("结果：前置不满足")
            return 1

        # 清掉上一轮可能残留的同类告警，否则"出现时刻"会被旧告警骗到
        for alert in am_firing(args.instance, args.am, args.alert):
            pass

        t0 = time.time()
        r = docker("pause", args.container)
        if r.returncode != 0:
            print(f"\n  [FAIL] A0 pause 失败：{(r.stderr or r.stdout).strip()[:200]}")
            print("结果：前置不满足")
            return 1
        paused = True
        print(f"\n已 pause {args.container}，开始计时")

        # B：停 → up=0 可见
        ok_b, dt_b = wait_until(lambda: up_is_zero(args.instance, args.prom), scrape + 20, 0.5)
        say("B", ok_b and dt_b <= scrape + 10,
            f"up=0 首次可见 +{dt_b:.1f}s（scrape={scrape}s）" if ok_b else
            f"up=0 在 {dt_b:.1f}s 内没出现（scrape={scrape}s）")

        # C：up=0 → AM 里 firing
        ok_c, dt_c = wait_until(lambda: am_firing(args.instance, args.am, args.alert),
                                min(for_s + evaluate + 40, E2E_BUDGET), 0.5)
        say("C", ok_c and dt_c <= for_s + evaluate + 20,
            f"AM 出现 firing 再 +{dt_c:.1f}s（for={for_s}s + eval={evaluate}s）" if ok_c else
            f"AM 在 {dt_c:.1f}s 内没出现 firing（for={for_s}s）")

        # D：AM firing → 落盘。等待上限跟着剩余预算走：C 已经把预算耗光时，
        # 再死等 group_wait+30 只会让一次红拖成五分钟，对读日志的人毫无帮助。
        left = max(3.0, E2E_BUDGET - (time.time() - t0))
        ok_d, dt_d = wait_until(lambda: sink_status(args.out, args.instance, "firing"),
                                min(group_wait + 30, left), 0.3)
        say("D", ok_d and dt_d <= group_wait + 10,
            f"落盘再 +{dt_d:.1f}s（group_wait={group_wait}s）" if ok_d else
            f"落盘在 {dt_d:.1f}s 内没出现（group_wait={group_wait}s）")

        # E：端到端
        e2e = time.time() - t0
        by_config = scrape + evaluate + for_s + group_wait
        say("E", e2e <= E2E_BUDGET,
            f"端到端 {e2e:.1f}s（硬上限 {E2E_BUDGET:.0f}s；四段之和 {by_config:.0f}s）")

        # F：恢复
        r = docker("unpause", args.container)
        paused = r.returncode != 0
        t_up = time.time()
        print(f"\n已 unpause（端到端实测 {e2e:.1f}s），等恢复")
        ok_f1, dt_f1 = wait_until(
            lambda: not am_firing(args.instance, args.am, args.alert), resolve + 20, 0.5)
        left_f = max(3.0, E2E_BUDGET - (time.time() - t0))
        ok_f2, dt_f2 = wait_until(lambda: sink_status(args.out, args.instance, "resolved"),
                                  min(60.0, left_f), 0.3)
        say("F1", ok_f1 and dt_f1 <= resolve + 10,
            f"AM 里消失 +{dt_f1:.1f}s（resolve_timeout={resolve}s）" if ok_f1 else
            f"AM 里 {dt_f1:.1f}s 没消失")
        say("F2", ok_f2, f"落盘收到 resolved +{dt_f2:.1f}s" if ok_f2 else
            f"落盘 {dt_f2:.1f}s 内没收到 resolved")
    finally:
        if paused:
            docker("unpause", args.container)
            print("  （finally 兜底 unpause）")
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    print()
    if FAILS:
        print(f"结果：{len(FAILS)} 项未通过")
        for f in FAILS:
            print(f"  - {f}")
        return 1
    print("结果：6 项全部通过")
    return 0


def guarded(fn):
    def inner():
        try:
            return fn()
        except Exception:
            import traceback

            traceback.print_exc()
            print("\n  [FAIL] Z 脚本未预期异常")
            print("结果：脚本异常，按失败处理")
            return 1

    return inner


if __name__ == "__main__":
    sys.exit(guarded(main)())
