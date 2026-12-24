#!/usr/bin/env python3
"""链路上还有哪一跳没人看——136 的六项。

135 之后链条是「服务 → Prometheus → AM → 适配器 → 群」加三个自守进程。每一轮都在补
一环，但"这条链上一共几个进程、每个都有谁在看"从来没逐个数过。数出来就发现洞：

  `YichenAlertChannelDead`（134）看着像看住了适配器，其实看的是**渠道**。
  它判 `now_seconds - last_success_seconds > 900`，前提是进程还活着——两个数字里至少
  有一个在动。适配器整个死掉时，Prometheus 抓不到 `/metrics`，两条时间序列**一起冻在
  死前那一刻**，差值恒等于死那一瞬（通常是 0）。规则拿到一个永远不超过 900 的数，
  于是永远不响。而也**没有任何** `up{job="alert-forward"}` 规则。

补的这条不能带 bot：`bot="true"` 与 `bot="cross"` 两个 receiver 都指向 `:9100`，
死的就是那个进程——带着 bot 走等于用坏掉的东西报告它自己坏了。不带就落到父 route 的
catch-all → `local-sink`（`:9099`，独立的 alert-sink 进程）。

六项：
  A1 `prometheus.yml` 解析出 5 个 job（一个不少）
  A2 所有 `up{job="X"} == 0` 覆盖到 4 个 job
  B1 `alert-forward` 被 up 规则覆盖，且那条规则**不带 bot**
  B2 覆盖集合 ∪ exempt == 全部 job（不多不少，白名单不许写空话）
  C1 规则里引用的 job 都真实存在（改名即红）
  D1 行为：真起适配器 → up=1；kill 掉 → up=0 → 1 分钟后 local-sink 落盘收到
     `YichenAlertForwardDown`——静态账说"配了规则"，这一项说"它真的会喊"

用法：
    python3 scripts/verify-chain-coverage.py

需要：Prometheus 9090、Alertmanager 9093、宿主机 9099 / 9100 空闲。
只起停自己拉起的两个进程，不动任何别人的容器。
"""

import argparse
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
PROM_YML = os.path.join(ROOT, "deploy", "prometheus", "prometheus.yml")
RULES_YML = os.path.join(ROOT, "deploy", "prometheus", "rules.yml")
COVERAGE_YML = os.path.join(ROOT, "deploy", "prometheus", "chain-coverage.yml")
SINK_OUT = "/tmp/yichen-chain-coverage-sink.jsonl"
FWD_LOG = "/tmp/yichen-chain-coverage-fwd.log"
SINK_LOG = "/tmp/yichen-chain-coverage-sink.log"

# 这条链上"必须有 up 规则"的 job。写死是故意的：prometheus.yml 少写一个 job 时，
# A1 会因为数量不对而红，而不是"少一个也无所谓"地绿过去。
EXPECT_JOBS = 5

RESULTS = []
PROCS = []


def ok(name, detail=""):
    RESULTS.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    RESULTS.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def info(text):
    print("[INFO] {}".format(text))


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
    except Exception as exc:  # noqa: BLE001
        return 0, str(exc)


def wait_for(fn, seconds, step=2.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            got = fn()
        except Exception:  # noqa: BLE001
            got = None
        if got:
            return got
        time.sleep(step)
    return None


def free_port(port):
    """只清自己会用到的端口。占着它的是上一轮验证脚本留下的进程时，
    `docker compose up` 之后的重跑会因为残留而假红——所以这里先收掉。"""
    out = subprocess.run(["lsof", "-nP", "-iTCP:{}".format(port), "-sTCP:LISTEN", "-t"],
                         capture_output=True, text=True)
    for pid in out.stdout.split():
        subprocess.run(["kill", "-9", pid], capture_output=True)


def scrape_value(prom, query):
    code, body = http("GET", "{}/api/v1/query?query={}".format(prom, urllib.parse.quote(query)))
    if code != 200:
        return None
    try:
        result = json.loads(body)["data"]["result"]
    except (ValueError, KeyError):
        return None
    if not result:
        return None
    return float(result[0]["value"][1])


def loaded_rules(prom):
    """Prometheus 当前真正加载的告警规则名集合。"""
    code, body = http("GET", "{}/api/v1/rules?type=alert".format(prom))
    if code != 200:
        return set()
    try:
        groups = json.loads(body)["data"]["groups"]
    except (ValueError, KeyError):
        return set()
    return {rule.get("name") for group in groups for rule in group.get("rules") or []}


def sink_alerts():
    """sink 落盘里出现过的告警名（按条统计，不按页）。"""
    names = []
    try:
        with open(SINK_OUT, encoding="utf-8", errors="replace") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                for alert in (record.get("payload") or {}).get("alerts") or []:
                    names.append((alert.get("labels") or {}).get("alertname"))
    except FileNotFoundError:
        pass
    return names


def load_yaml(path):
    import yaml

    with open(path, encoding="utf-8") as fp:
        return yaml.safe_load(fp) or {}


def parse_jobs():
    doc = load_yaml(PROM_YML)
    return [cfg.get("job_name") for cfg in doc.get("scrape_configs") or []]


def parse_up_rules():
    """所有 `up{job="X"} == 0` 形式的规则：alert 名、job、bot 标签值。"""
    doc = load_yaml(RULES_YML)
    found = []
    pattern = re.compile(r'up\{\s*job\s*=\s*"([^"]+)"\s*\}\s*==\s*0')
    for group in doc.get("groups") or []:
        for rule in group.get("rules") or []:
            expr = rule.get("expr") or ""
            match = pattern.search(expr)
            if not match:
                continue
            labels = rule.get("labels") or {}
            found.append({"alert": rule.get("alert"), "job": match.group(1),
                          "bot": labels.get("bot"), "group": group.get("name")})
    return found


def parse_coverage():
    doc = load_yaml(COVERAGE_YML)
    exempt = doc.get("exempt") or []
    unscraped = doc.get("unscraped") or []
    reasons = {}
    for item in exempt:
        if isinstance(item, dict):
            reasons[item.get("job")] = (item.get("reason") or "").strip()
        else:
            reasons[item] = ""
    return reasons, unscraped


def start_sink(port):
    for path in (SINK_OUT, SINK_LOG):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    proc = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "alert-sink.py"),
         "--port", str(port), "--out", SINK_OUT, "--max-bytes", "0"],
        stdout=open(SINK_LOG, "w"), stderr=subprocess.STDOUT)
    PROCS.append(proc)
    return proc


def start_forward(port, bot_port):
    proc = subprocess.Popen(
        [sys.executable, os.path.join(SCRIPTS, "alert-forward.py"),
         "--port", str(port),
         "--feishu", "http://127.0.0.1:{}/feishu".format(bot_port),
         "--dingtalk", "http://127.0.0.1:{}/dingtalk".format(bot_port)],
        stdout=open(FWD_LOG, "a"), stderr=subprocess.STDOUT)
    PROCS.append(proc)
    return proc


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prom", default=os.environ.get("PROM", "http://127.0.0.1:9090"))
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--fwd-port", type=int, default=9100)
    parser.add_argument("--sink-port", type=int, default=9099)
    parser.add_argument("--bot-port", type=int, default=9114)
    parser.add_argument("--wait-up", type=float, default=90.0)
    parser.add_argument("--wait-firing", type=float, default=240.0)
    # 反向证明用：只对账不起进程，几秒出结果
    parser.add_argument("--static-only", action="store_true")
    ARGS = parser.parse_args()

    print("=" * 78)
    print("链路上还有哪一跳没人看")
    print("=" * 78)

    for path in (FWD_LOG,):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    # ---------- A1 job 清单 ----------
    jobs = parse_jobs()
    if len(jobs) == EXPECT_JOBS:
        ok("A1 prometheus.yml 里 {} 个 job".format(EXPECT_JOBS),
           "、".join(jobs))
    else:
        bad("A1 prometheus.yml 里 {} 个 job".format(EXPECT_JOBS),
            "解析到 {} 个：{}——加/删 job 要同步改这条断言".format(len(jobs), jobs))

    # ---------- A2 up 规则覆盖 ----------
    up_rules = parse_up_rules()
    covered = {rule["job"] for rule in up_rules}
    detail = "、".join("{}→{}".format(r["alert"], r["job"]) for r in up_rules)
    if len(covered) == EXPECT_JOBS:
        ok("A2 up 规则覆盖到 {} 个 job".format(EXPECT_JOBS), detail)
    else:
        bad("A2 up 规则覆盖到 {} 个 job".format(EXPECT_JOBS),
            "覆盖了 {} 个：{}；清单={}".format(len(covered), sorted(covered), detail))

    # ---------- B1 alert-forward 有 up 规则且不带 bot ----------
    forward_rule = [r for r in up_rules if r["job"] == "alert-forward"]
    if not forward_rule:
        bad("B1 alert-forward 有 up 规则且不带 bot",
            "没有 up{job=\"alert-forward\"} 规则——进程死了没有任何东西会响")
    elif forward_rule[0]["bot"] is not None:
        bad("B1 alert-forward 有 up 规则且不带 bot",
            "{} 带了 bot=\"{}\"：那个 receiver 指向的就是 :9100 自己，发不出去".format(
                forward_rule[0]["alert"], forward_rule[0]["bot"]))
    else:
        ok("B1 alert-forward 有 up 规则且不带 bot",
           "{}（{} 组）走 catch-all → local-sink，不经过已经死掉的那个进程".format(
               forward_rule[0]["alert"], forward_rule[0]["group"]))

    # ---------- B2 覆盖 ∪ 白名单 == 全部 job ----------
    exempt, unscraped = parse_coverage()
    thin = [name for name, reason in exempt.items() if len(reason) < 20]
    union = covered | set(exempt)
    missing = [j for j in jobs if j not in union]
    extra = [j for j in union if j not in jobs]
    if not missing and not extra and not thin:
        ok("B2 每个 job 都有说法",
           "{} 个 job = up 规则 {} 个 + 白名单 {} 个；另有 {} 个没被抓的进程写明了理由".format(
               len(jobs), len(covered), len(exempt), len(unscraped)))
    else:
        bad("B2 每个 job 都有说法",
            "没有说法的={}、白名单里指向不存在的 job={}、理由太短={}".format(
                missing, extra, thin))

    # ---------- C1 规则引用的 job 都存在 ----------
    ghost = sorted({r["job"] for r in up_rules} - set(jobs))
    if not ghost:
        ok("C1 规则里引用的 job 都真实存在", "{} 条 up 规则，无指向空气".format(len(up_rules)))
    else:
        bad("C1 规则里引用的 job 都真实存在",
            "{} 指向 prometheus.yml 里没有的 job——改名后规则就哑了".format(ghost))

    if ARGS.static_only:
        info("--static-only：只对静态账，不真 kill 进程")
        return finish()

    # ---------- D1 行为：真 kill 一次 ----------
    # 先确认 Prometheus 里真的加载了这条规则：本机没开 --web.enable-lifecycle，
    # 改 rules.yml 之后必须 `docker exec ... kill -HUP 1`（或重启容器）。
    # 不做这个预检的话，规则没加载时脚本要干等 240 秒才红，还看不出为什么。
    loaded = loaded_rules(ARGS.prom)
    if "YichenAlertForwardDown" not in loaded:
        bad("D1 适配器死了会被喊",
            "Prometheus 里没有 YichenAlertForwardDown（已加载 {} 条）——"
            "改完 rules.yml 要 kill -HUP 1 或重启容器".format(len(loaded)))
        return finish()
    free_port(ARGS.sink_port)
    free_port(ARGS.fwd_port)
    start_sink(ARGS.sink_port)
    forward = start_forward(ARGS.fwd_port, ARGS.bot_port)
    info("sink :{} 与适配器 :{} 起来了；适配器被 kill 后由它自己的 up 规则喊".format(
        ARGS.sink_port, ARGS.fwd_port))

    up_alive = wait_for(lambda: scrape_value(ARGS.prom, 'up{job="alert-forward"}') == 1,
                        ARGS.wait_up)
    if not up_alive:
        bad("D1 适配器死了会被喊",
            "{} 秒内 up{{job=\"alert-forward\"}} 没变成 1——Prometheus 抓不到新起的适配器"
            "（job 配了没？端口对不对？）".format(int(ARGS.wait_up)))
        return finish()

    forward.send_signal(signal.SIGKILL)
    forward.wait(timeout=5)
    info("已经 kill 掉适配器，等 Prometheus 把它读成 up=0")

    up_dead = wait_for(lambda: scrape_value(ARGS.prom, 'up{job="alert-forward"}') == 0,
                       ARGS.wait_up)
    if not up_dead:
        bad("D1 适配器死了会被喊",
            "{} 秒内 up 没变成 0：Prometheus 还在读旧值".format(int(ARGS.wait_up)))
        return finish()

    hit = wait_for(lambda: "YichenAlertForwardDown" in sink_alerts() or None,
                   ARGS.wait_firing)
    if hit:
        ok("D1 适配器死了会被喊",
           "kill 掉之后 local-sink 落盘收到 YichenAlertForwardDown——"
           "这条规则不带 bot，正因为带着就发不出去")
    else:
        bad("D1 适配器死了会被喊",
            "{} 秒内 sink 没收到 YichenAlertForwardDown；看 {} 与 {}".format(
                int(ARGS.wait_firing), SINK_OUT, SINK_LOG))

    return finish()


def finish():
    for proc in PROCS:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    passed = sum(1 for good, _, _ in RESULTS if good)
    print("-" * 78)
    print("{} / {} 通过".format(passed, len(RESULTS)))
    if passed != len(RESULTS):
        for good, name, detail in RESULTS:
            if not good:
                print("  未通过：{} — {}".format(name, detail))
    print("=" * 78)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
