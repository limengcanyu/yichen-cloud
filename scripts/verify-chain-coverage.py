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
  A1 `prometheus.yml` 解析出 6 个 job（一个不少）
  A2 所有 `up{job="X"} == 0` 覆盖到 6 个 job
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
import datetime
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

import sink_guard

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
EXPECT_JOBS = 6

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


def require_free(port, label=""):
    """起进程前：端口被占就红，绝不 kill。理由见 docs/design/port-guard.md。

    这一版之前是 `lsof … | xargs kill -9`，136 的注释里自己写着"会 kill 9099/9100
    占位进程"。本机跑时那可能是用户正开着的 alert-sink / alert-forward。
    """
    with socket.socket() as sock:
        sock.settimeout(0.4)
        if sock.connect_ex(("127.0.0.1", port)) == 0:
            raise SystemExit(
                "端口 {}（{}）被占用，先看是谁再决定：\n"
                "  lsof -nP -iTCP:{} -sTCP:LISTEN\n"
                "确认那是上一轮的残留再 kill；本脚本不会替你杀进程。".format(
                    port, label or "验证进程", port))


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


def am_has(am, alertname):
    """AM 里有没有这条告警（只看 active 那批）。读不到返回 None——

    不能把"读不到"当成"没有"：那样 D1 的基线检查会在 AM 挂掉时假绿。
    """
    code, body = http("GET", "{}/api/v2/alerts?filter=alertname%3D{}".format(am, alertname))
    if code != 200:
        return None
    try:
        items = json.loads(body)
    except ValueError:
        return None
    return any((item.get("labels") or {}).get("alertname") == alertname for item in items)


def parse_epoch(text):
    """RFC3339 → epoch 秒。解析不了返回 0（于是它永远"不晚于 kill 时刻"）。"""
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError, TypeError):
        return 0.0


def sink_alerts():
    """sink 落盘里的告警条目：名字 + startsAt（判断是不是这次 kill 引发的那一条）。"""
    found = []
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
                    labels = alert.get("labels") or {}
                    found.append({"alertname": labels.get("alertname"),
                                  "startsAt": alert.get("startsAt") or ""})

    except FileNotFoundError:
        pass
    return found


def read_text(path):
    with open(path, encoding="utf-8") as fp:
        return fp.read()


# 三个解析器都不依赖 PyYAML。136 第一次推送就是栽在这里：本机沙箱解释器带 yaml，
# CI 的 python3 没有，脚本 3.5 秒崩在 `import yaml`，退出码又被 `| tee` 吞掉，
# 于是步骤 4 秒绿——"验证跑过了"其实是没跑。装了 yaml 才跑得通的验证等于没跑。
def parse_jobs():
    """`prometheus.yml` 里所有 job_name，按出现顺序。"""
    jobs = []
    for line in read_text(PROM_YML).splitlines():
        match = re.match(r'\s*-?\s*job_name:\s*"?([^"\s#]+)"?\s*$', line)
        if match:
            jobs.append(match.group(1))
    return jobs


def parse_up_rules():
    """所有 `up{job="X"} == 0` 形式的规则：alert 名、job、bot 标签值。

    按缩进走：`  - name:` 是组、`      - alert:` 是规则、`        expr:` 是表达式、
    `          bot:` 落在 labels 段里。rules.yml 只有这一种写法，够用；哪天写歪了
    就解析不出来，A2 会因为"少覆盖一个 job"红，而不是悄悄绿。
    """
    pattern = re.compile(r'up\{\s*job\s*=\s*"([^"]+)"\s*\}\s*==\s*0')
    found = []
    group = None
    cur = None
    labels_indent = None
    expr_indent = None
    for raw in read_text(RULES_YML).splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        line = raw.strip()
        if indent == 2 and line.startswith("- name:"):
            group = line.split(":", 1)[1].strip().strip('"')
            continue
        if indent == 6 and line.startswith("- alert:"):
            if cur:
                found.append(cur)
            cur = {"alert": line.split(":", 1)[1].strip().strip('"'), "expr": "",
                   "bot": None, "group": group}
            labels_indent = None
            expr_indent = None
            continue
        if cur is None:
            continue
        if line.startswith("expr:") and expr_indent is None:
            value = line.split(":", 1)[1].strip()
            # `expr: |` 是块标量（YichenServiceDown 就是这么写的：label_replace 套两层）。
            # 当成空表达式处理就会漏掉这条规则，A2 直接少算一个 job。
            if value in ("|", ">", "|-", ">-", ""):
                expr_indent = indent
                cur["expr"] = ""
            else:
                cur["expr"] = value
            continue
        if expr_indent is not None:
            if indent > expr_indent:
                cur["expr"] = (cur["expr"] + " " + line).strip()
                continue
            expr_indent = None
        if line == "labels:":
            labels_indent = indent
            continue
        if labels_indent is not None:
            if indent > labels_indent and line.startswith("bot:"):
                cur["bot"] = line.split(":", 1)[1].strip().strip('"')
            elif indent <= labels_indent:
                labels_indent = None
    if cur:
        found.append(cur)
    rules = []
    for rule in found:
        match = pattern.search(rule["expr"])
        if match:
            rules.append({"alert": rule["alert"], "job": match.group(1),
                          "bot": rule["bot"], "group": rule["group"]})
    return rules


def parse_coverage():
    """白名单与"没被抓的进程"。理由写空话，B2 会红。"""
    reasons = {}
    unscraped = []
    evidence = {}
    section = None
    job = None
    cur = None
    buf = []

    def flush():
        if job is not None:
            text = " ".join(part.strip() for part in buf if part.strip())
            reasons[job] = re.sub(r"^>-?", "", text).strip()

    for raw in read_text(COVERAGE_YML).splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        line = raw.strip()
        if indent == 0 and line.startswith("exempt:"):
            flush()
            job, buf, section = None, [], "exempt"
            continue
        if indent == 0 and line.startswith("unscraped:"):
            flush()
            job, buf, section, cur = None, [], "unscraped", None
            continue
        if section == "exempt":
            if line.startswith("- job:") or line.startswith("- name:"):
                flush()
                job = line.split(":", 1)[1].strip().strip('"')
                buf = []
            elif line.startswith("reason:"):
                buf = [line.split(":", 1)[1]]
            elif job is not None:
                buf.append(line)
        elif section == "unscraped":
            if line.startswith("- process:"):
                cur = line.split(":", 1)[1].strip()
                unscraped.append(cur)
            elif line.startswith("evidence:") and cur is not None:
                evidence[cur] = line.split(":", 1)[1].strip().strip('"')
    flush()
    return reasons, unscraped, evidence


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
    # 等端口真的归自己：`sink_guard.ensure()` 一进门就问 `GET /`，慢启动时会扑空，
    # 报成"9099 上问不到 sink"——那是它起晚了，不是它哑了。pid 对上才算归自己。
    deadline = time.time() + 10
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit("接收端没起来（退出码 {}），看 {} 与 {}".format(
                proc.returncode, SINK_LOG, SINK_OUT))
        snap = sink_guard.health(port)
        if snap and snap.get("pid") == proc.pid:
            return proc
        time.sleep(0.2)
    raise SystemExit("10 秒内 :{} 没归到新起的接收端（pid {}），看 {}".format(
        port, proc.pid, SINK_LOG))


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
    # 等基线干净：起进程后 up=1，规则转 inactive，AM 再等一个 resolve_timeout（1m）
    # 才把那条从 /api/v2/alerts 里摘掉。本机留着上一轮的 firing 时要走这条路。
    parser.add_argument("--wait-baseline", type=float, default=180.0)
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
    exempt, unscraped, evidence = parse_coverage()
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

    # ---------- B3 豁免要有证据，不是"能讲通" ----------
    # 151：AM 写在 unscraped 里三年了，理由一直很顺；可 132 只验过 guard 自己被杀，
    # 从没 pause 过 AM。"讲得通"和"验过"是两件事，而前者可以一直骗自己。
    # 判据三条：脚本在、脚本里真有那一项、证据里带数字（测过就要能报出量）。
    missing_ev = [p for p in unscraped if not evidence.get(p)]
    broken = []
    for proc in unscraped:
        ev = evidence.get(proc)
        if not ev:
            continue
        path, _, item = ev.partition("#")
        script = os.path.join(ROOT, path.strip())
        if not os.path.isfile(script):
            broken.append("{}：{} 不存在".format(proc, path.strip()))
            continue
        if item and item.split()[0] not in read_text(script):
            broken.append("{}：{} 里找不到项「{}」".format(proc, path.strip(), item.split()[0]))
        if not re.search(r"\d", ev):
            broken.append("{}：证据里没有数字（测过就要能报出量）".format(proc))
    if not missing_ev and not broken:
        ok("B3 豁免都有证据",
           "{} 个没被抓的进程，每个都带 evidence（脚本 + 项 + 实测数字）".format(len(unscraped)))
    else:
        bad("B3 豁免都有证据",
            "没有 evidence 的={}、证据对不上的={}——豁免不是免检，是把检查挪到别处并留下凭据".format(
                missing_ev, broken))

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
    require_free(ARGS.sink_port, "落盘接收端")
    require_free(ARGS.fwd_port, "群适配器")
    sink_proc = start_sink(ARGS.sink_port)
    # 尺子自证：D1 要等"kill 之后落盘了一条"，这个等待只有接收端真在记账才算数。
    # 判据按 alertname == YichenAlertForwardDown 过滤，哨兵（YichenSinkGuard）不会混进去。
    sink_guard.ensure(ARGS.sink_port, out=SINK_OUT, proc=sink_proc)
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

    # 基线必须干净。这条告警如果早在 firing，AM 每 group_interval 会重推一次，
    # "sink 里出现过这个名字"就成立了——那证明的是"它一直在响"，不是"这次 kill 引发的"。
    # 136 改完去 yaml 后在本机 26 秒就绿了，正是踩这个：for 1m 根本没过去。
    # 读不到 AM 不算干净（None != False），宁可红也不假绿。
    clean = wait_for(lambda: am_has(ARGS.am, "YichenAlertForwardDown") is False,
                     ARGS.wait_baseline)
    if not clean:
        bad("D1 适配器死了会被喊",
            "基线不干净：{} 秒内 AM 里 YichenAlertForwardDown 没清掉（或读不到 AM）——"
            "分不清\"早就 firing 的重推\"和\"这次 kill 引发的\"".format(int(ARGS.wait_baseline)))
        return finish()
    info("基线干净：AM 里没有 YichenAlertForwardDown，接下来这一次只能是 kill 引发的")

    killed_at = time.time()
    forward.send_signal(signal.SIGKILL)
    forward.wait(timeout=5)
    info("已经 kill 掉适配器，等 Prometheus 把它读成 up=0")

    up_dead = wait_for(lambda: scrape_value(ARGS.prom, 'up{job="alert-forward"}') == 0,
                       ARGS.wait_up)
    if not up_dead:
        bad("D1 适配器死了会被喊",
            "{} 秒内 up 没变成 0：Prometheus 还在读旧值".format(int(ARGS.wait_up)))
        return finish()

    hit = wait_for(lambda: next((item for item in sink_alerts()
                                if item["alertname"] == "YichenAlertForwardDown"
                                and parse_epoch(item["startsAt"]) >= killed_at - 5), None),
                   ARGS.wait_firing)
    if hit:
        ok("D1 适配器死了会被喊",
           "kill 之后 local-sink 落盘收到一条 startsAt 在这次 kill 之后的 YichenAlertForwardDown"
           "（{}）——这条规则不带 bot，正因为带着就发不出去".format(hit["startsAt"]))
    else:
        bad("D1 适配器死了会被喊",
            "{} 秒内 sink 没收到\"这次 kill 引发\"的 YichenAlertForwardDown；看 {} 与 {}".format(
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
    # 自证串：CI 步骤 grep 这一行。136 第一次推送时脚本崩在 import yaml，步骤却绿了
    # （4 秒），只能靠耗时反推"可能没跑"。耗时是间接证据，这一行是直接证据。
    print("CHECKS={} PASS={}".format(len(RESULTS), passed))
    if passed != len(RESULTS):
        for good, name, detail in RESULTS:
            if not good:
                print("  未通过：{} — {}".format(name, detail))
    print("=" * 78)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
