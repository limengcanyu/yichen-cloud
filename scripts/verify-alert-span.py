#!/usr/bin/env python3
"""恢复页那个「持续：N 秒」到底算得对不对——用真规则跑一次完整闭环。

上一轮（第一百零八轮）给解除页加了「持续：4 分 12 秒」，但两层证据都到不了"数值真"：

- `verify-alert-forward.py` 的 O 项喂的是**合成载荷**，只能证明格式化分段对；
- `verify-alert-rules.sh` 第 8 节用的是 `POST /api/v2/alerts` 造的探针，而 AM 收到带 `endsAt`
  的 POST 时会把 `startsAt` 一起写成那一刻，所以那条断言里的值必然是 `0 秒`。

真实时长只有**规则自己评估出来的告警**给得出：`startsAt` 是 Prometheus 第一次判定为真的时刻，
`endsAt` 是它判定为假的时刻。这个脚本用生产里现成的一条规则把这件事跑通：

    docker stop user-service → up{instance="user-service:8201"} == 0 → for 1m → 真 firing
    docker start user-service → up 回到 1 → 真 resolved → 适配器渲染出「持续：…」

六项断言：

A 前置：容器在跑、`up` 为 1、Alertmanager 里没有残留的 `YichenServiceDown`、适配器起得来，
  并且临时给 `YichenServiceDown` 加了一条 `receiver: group-bot` 的路由（真实规则不带 `bot`
  标签，只走 local-sink，适配器根本收不到它——这是上一版脚本第一跑 3/5 的原因）；
B 停掉容器后真的 firing（等的就是 `for: 1m`，不抄近路塞告警）；
C 起回来后 `up` 回到 1、Alertmanager 里这条告警被摘掉；
D 适配器收到的那一页解除通知里，`YichenServiceDown` 带着 `持续：N 分 N 秒`，且 N > 0；
E 那个 N 与实际停机时长吻合（误差 ≤ 90 秒）——证明它是从载荷里算出来的，不是写死的常量；
F 临时路由已从 `alertmanager.yml` 摘掉并热加载（生效配置里再查不到这条规则名）。

用法：
    python3 scripts/verify-alert-span.py

需要：全栈在跑（`deploy/docker-compose.yml`）、:9100 空闲、约 3~4 分钟。
脚本自己会在 finally 里把 user-service 拉回来，中途 Ctrl-C 也不会把它留在停止状态。
"""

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

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
FORWARD = os.environ.get("FORWARD", os.path.join(SCRIPT_DIR, "alert-forward.py"))
AM_CONF = os.environ.get(
    "SPAN_AM_CONF", os.path.join(os.path.dirname(SCRIPT_DIR), "deploy", "alertmanager", "alertmanager.yml"))
AM_CONF_BAK = "/tmp/yichen-span-alertmanager.yml.bak"
ADAPTER_PORT = int(os.environ.get("SPAN_ADAPTER_PORT", "9100"))
ADAPTER_LOG = os.environ.get("SPAN_ADAPTER_LOG", "/tmp/yichen-span-adapter.log")
PROM = os.environ.get("PROM", "http://127.0.0.1:9090")
AM = os.environ.get("AM", "http://127.0.0.1:9093")
CONTAINER = os.environ.get("SPAN_CONTAINER", "yichen-cloud-user-service-1")
INSTANCE = os.environ.get("SPAN_INSTANCE", "user-service:8201")
RULE = "YichenServiceDown"

FIRE_TIMEOUT = int(os.environ.get("SPAN_FIRE_TIMEOUT", "180"))
RESOLVE_TIMEOUT = int(os.environ.get("SPAN_RESOLVE_TIMEOUT", "180"))
PAGE_TIMEOUT = int(os.environ.get("SPAN_PAGE_TIMEOUT", "180"))
TOLERANCE = int(os.environ.get("SPAN_TOLERANCE", "90"))

results = []
adapter = None
installed = False


def ok(name, detail):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def http(method, url, body=None, timeout=5):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError):
        # 端口还没起来/刚被 kill：当成"没拿到"而不是抛栈——探测本来就是轮询
        return 0, ""


def up_value():
    """up{instance="…"}：1 在采集，0 采集失败。取不到就回 None。"""
    query = 'up{{job="yichen-services",instance="{}"}}'.format(INSTANCE)
    status, body = http("GET", PROM + "/api/v1/query?" + urllib.parse.urlencode({"query": query}))
    if status != 200:
        return None
    try:
        result = json.loads(body)["data"]["result"]
    except (KeyError, ValueError):
        return None
    if not result:
        return None
    try:
        return int(float(result[0]["value"][1]))
    except (KeyError, IndexError, ValueError):
        return None


def am_alerts():
    status, body = http("GET", AM + "/api/v2/alerts")
    if status != 200:
        return []
    try:
        return json.loads(body)
    except ValueError:
        return []


def am_firing():
    """Alertmanager 里这条规则、这个实例、还挂着的告警条数。"""
    return sum(1 for a in am_alerts()
               if (a.get("labels") or {}).get("alertname") == RULE
               and (a.get("labels") or {}).get("instance") == INSTANCE
               and (a.get("status") or {}).get("state") == "active")


def docker(*args):
    return subprocess.run(["docker"] + list(args), capture_output=True, text=True)


MATCHER = 'alertname="{}"'.format(RULE)

ROUTE_BLOCK = (
    "    # 临时（verify-alert-span.py 用，跑完就还原）：真实规则不带 bot 标签，只走 local-sink，\n"
    "    # 适配器收不到；要验它渲染出的「持续：」就得让它也有一份。\n"
    "    - matchers: ['{}']\n"
    "      receiver: group-bot\n"
    "      continue: true\n"
    "      group_wait: 5s\n"
    "      group_interval: 30s\n"
).format(MATCHER)


def am_config_original():
    """AM 生效配置：`/api/v2/status` 里解析后重新序列化的那份（默认值也会打印出来）。"""
    status, body = http("GET", AM + "/api/v2/status")
    if status != 200:
        return ""
    try:
        return json.loads(body).get("config", {}).get("original", "")
    except ValueError:
        return ""


def reload_am():
    status, _ = http("POST", AM + "/-/reload", body=None)
    return status == 200


def install_route():
    """在 catch-all 之前插一条 `alertname="YichenServiceDown"` → group-bot。

    必须排在 `alertname=~".+"` 那条前面：路由按顺序匹配，catch-all 没有 continue，
    命中就停，排后面等于没写。
    """
    with open(AM_CONF, "rb") as fh:
        original = fh.read()
    text = original.decode("utf-8")
    if MATCHER in text:
        return False, "{} 里已经有 {} 这条路由，先还原再跑".format(AM_CONF, MATCHER)
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.rstrip("\n") == "  routes:":
            lines.insert(index + 1, ROUTE_BLOCK)
            break
    else:
        return False, "{} 里找不到 `  routes:`，配置形态变了".format(AM_CONF)
    with open(AM_CONF_BAK, "wb") as fh:
        fh.write(original)
    with open(AM_CONF, "wb") as fh:
        fh.write("".join(lines).encode("utf-8"))
    if not reload_am():
        return False, "热加载失败——插进去的 YAML 大概不合法"
    if MATCHER not in am_config_original():
        return False, "热加载 200 了，但生效配置里看不到 {}，路由没吃进去".format(MATCHER)
    return True, "生效配置里已有 {} → group-bot".format(MATCHER)


def restore_config():
    """把 alertmanager.yml 还原成跑之前那份，并确认生效配置里再查不到这条规则名。"""
    try:
        with open(AM_CONF_BAK, "rb") as fh:
            backup = fh.read()
    except OSError:
        return True, "没有备份（说明没改过）"
    with open(AM_CONF, "wb") as fh:
        fh.write(backup)
    reload_am()
    residue = MATCHER in am_config_original()
    try:
        os.remove(AM_CONF_BAK)
    except OSError:
        pass
    if residue:
        return False, "还原了文件，但生效配置里还挂着 {}——热加载没生效".format(MATCHER)
    return True, "alertmanager.yml 已还原，生效配置里查不到 {}".format(MATCHER)


def container_running():
    out = docker("inspect", "-f", "{{.State.Running}}", CONTAINER)
    return out.returncode == 0 and out.stdout.strip() == "true"


def require_free(port, label=""):
    """起进程前：端口被占就红，绝不 kill。理由见 docs/design/port-guard.md。

    以前这里是 `lsof … | kill -9`：本机跑会把真开着的适配器一起打掉。
    """
    with socket.socket() as sock:
        sock.settimeout(0.4)
        if sock.connect_ex(("127.0.0.1", port)) == 0:
            raise SystemExit(
                "端口 {}（{}）被占用，先看是谁再决定：\n"
                "  lsof -nP -iTCP:{} -sTCP:LISTEN\n"
                "确认那是上一轮的残留再 kill；本脚本不会替你杀进程。".format(
                    port, label or "验证进程", port))


def start_adapter():
    """按 AM 路由里 group-bot 指的那个端口起适配器：--dry-run 只翻译不发群。"""
    require_free(ADAPTER_PORT, "群适配器")
    try:
        os.remove(ADAPTER_LOG)
    except OSError:
        pass
    proc = subprocess.Popen(
        [sys.executable, FORWARD, "--port", str(ADAPTER_PORT), "--dry-run", "--verbose",
         "--feishu", "http://127.0.0.1:9/none"],
        stdout=open(ADAPTER_LOG, "w", encoding="utf-8"), stderr=subprocess.STDOUT)
    for _ in range(20):
        time.sleep(0.5)
        status, body = http("GET", "http://127.0.0.1:{}/".format(ADAPTER_PORT), timeout=2)
        if status == 200 and "feishu" in body:
            return proc
    return proc


def adapter_block(marker, must_have):
    """在适配器日志里找以 marker 开头、含有 must_have 的那一页，返回整块文本。"""
    try:
        lines = open(ADAPTER_LOG, encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        return ""
    blocks, cur = [], None
    for line in lines:
        if line.startswith("【"):
            if cur:
                blocks.append(cur)
            cur = [line] if line.startswith(marker) else None
            continue
        if line.startswith("[forward]"):
            if cur:
                blocks.append(cur)
            cur = None
            continue
        if cur is not None:
            cur.append(line)
    if cur:
        blocks.append(cur)
    for block in reversed(blocks):
        text = "\n".join(block)
        if must_have in text:
            return text
    return ""


def span_seconds(text):
    """把「持续：3 分 12 秒（从开始响算起，不含判定等待）」翻成秒。

    口径说明里刻意不放数字（适配器那边写了原因），但这里仍只取「（」之前那段——
    以后谁往说明里加个数字，也不该被算进时长里。
    """
    match = re.search(r"^持续：(.+)$", text, re.M)
    if not match:
        return None
    parts = re.findall(r"(\d+)\s*(天|小时|分|秒)", match.group(1).split("（")[0])
    if not parts:
        return None
    unit = {"天": 86400, "小时": 3600, "分": 60, "秒": 1}
    return sum(int(num) * unit[name] for num, name in parts)


def main():
    global adapter, installed
    if not container_running():
        bad("A 前置：user-service 在跑", "{} 不是 running，先把全栈起来".format(CONTAINER))
        return finish()
    if up_value() != 1:
        bad("A 前置：user-service 在跑", "up{{instance=\"{}\"}} 不是 1（Prometheus 还没采到）".format(INSTANCE))
        return finish()
    if am_firing() != 0:
        bad("A 前置：没有残留的 {}".format(RULE),
            "Alertmanager 里已经挂着 {} 条——上次没收尾，先等它解除".format(am_firing()))
        return finish()
    adapter = start_adapter()
    if adapter.poll() is not None:
        bad("A 前置：适配器起得来", ":{} 起不来（端口被占？）".format(ADAPTER_PORT))
        return finish()
    installed, route_detail = install_route()
    if not installed:
        bad("A 前置：临时路由把 {} 送到适配器".format(RULE), route_detail)
        return finish()
    ok("A 前置：user-service 在跑、无残留告警、适配器就绪",
       "up=1，{} 无残留，适配器 :{}，{}".format(RULE, ADAPTER_PORT, route_detail))

    # B 停掉容器：等 Prometheus 采不到、再等满 for: 1m —— 这是真规则判定，不是塞告警
    t_stop = time.time()
    stopped = docker("stop", CONTAINER)
    if stopped.returncode != 0:
        bad("B 停掉 user-service 后真的 firing", "docker stop 失败：{}".format(stopped.stderr.strip()[:120]))
        return finish()
    fired = 0
    t_fire = None
    while time.time() - t_stop < FIRE_TIMEOUT:
        fired = am_firing()
        if fired:
            t_fire = time.time()
            break
        time.sleep(3)
    if fired:
        ok("B 停掉 user-service 后真的 firing",
           "{} 秒后 Alertmanager 里出现 {}（up=0 撑满 for: 1m）".format(int(t_fire - t_stop), RULE))
    else:
        bad("B 停掉 user-service 后真的 firing",
            "{} 秒内没等到 {}——规则没生效？for 被改长了？".format(FIRE_TIMEOUT, RULE))
        return finish()

    # C 起回来：up 回到 1，AM 里这条要自己消失
    started = docker("start", CONTAINER)
    t_start = time.time()
    if started.returncode != 0:
        bad("C 起回来后告警自己消失", "docker start 失败：{}".format(started.stderr.strip()[:120]))
        return finish()
    back = None
    while time.time() - t_start < RESOLVE_TIMEOUT:
        if up_value() == 1:
            back = time.time()
            break
        time.sleep(3)
    gone = None
    while time.time() - t_start < RESOLVE_TIMEOUT:
        if am_firing() == 0:
            gone = time.time()
            break
        time.sleep(3)
    if back and gone:
        ok("C 起回来后告警自己消失",
           "up 回 1 用了 {} 秒，Alertmanager 摘掉用了 {} 秒".format(
               int(back - t_start), int(gone - t_start)))
    else:
        bad("C 起回来后告警自己消失",
            "up 回来={}，摘掉={}（{} 秒窗口）".format(bool(back), bool(gone), RESOLVE_TIMEOUT))

    # D/E 解除页里的持续时长：D 要有且大于 0，E 要和实际停机时长吻合
    downtime = int(t_start - t_stop)
    text = ""
    deadline = time.time() + PAGE_TIMEOUT
    while time.time() < deadline:
        text = adapter_block("【告警恢复】", RULE)
        if text:
            break
        time.sleep(3)
    span = span_seconds(text) if text else None
    if text and span is not None and span > 0:
        # 数字对还不够：真实规则算的是 endsAt - startsAt，startsAt 是 for 满足后才算的，
        # 所以这个数天然比现场停机时长短。没有口径说明，值班的人只会觉得它算错了。
        if "不含判定等待" in text:
            ok("D 解除页写出了真实持续时长（带口径）",
               "{} 秒：{}".format(span, re.search(r"^持续：(.+)$", text, re.M).group(0)))
        else:
            bad("D 解除页写出了真实持续时长（带口径）",
                "有数字（{} 秒）但没写「不含判定等待」，值班的人会拿它和停机时长硬对".format(span))
    else:
        bad("D 解除页写出了真实持续时长（带口径）",
            "适配器日志里没找到带「持续：」的 {} 解除页（文本 {!r}）".format(RULE, text[-160:]))

    # 比对的是"我们亲眼看到它在响"的窗口（AM 里从有到无），不是停机时长：
    # 真实时长 = endsAt - startsAt，而 startsAt 是 `for: 1m` 满足后才算的，
    # 停机 73 秒里那 1 分钟 pending 不算"在响"。拿停机时长当基准只会得到 13 秒的假误差。
    firing_window = int(gone - t_fire) if (gone and t_fire) else None
    if span is None:
        bad("E 持续时长与告警真的响着的窗口吻合", "D 没拿到数，没法比")
    elif firing_window is None:
        bad("E 持续时长与告警真的响着的窗口吻合", "C 没拿到窗口端点，没法比")
    elif abs(span - firing_window) <= TOLERANCE:
        ok("E 持续时长与告警真的响着的窗口吻合",
           "算出 {} 秒，AM 里响了 {} 秒（误差 {} 秒 ≤ {}；停机 {} 秒里含 for: 1m 的 pending）".format(
               span, firing_window, abs(span - firing_window), TOLERANCE, downtime))
    else:
        bad("E 持续时长与告警真的响着的窗口吻合",
            "算出 {} 秒，AM 里响了 {} 秒，差 {} 秒——这是写死的还是算错了？".format(
                span, firing_window, abs(span - firing_window)))
    return finish()


def finish():
    global adapter, installed
    if installed:
        restored, detail = restore_config()
        if restored:
            ok("F 临时路由已还原", detail)
        else:
            bad("F 临时路由已还原", detail)
    if adapter is not None and adapter.poll() is None:
        adapter.kill()
        try:
            adapter.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    if failed:
        for _, name, detail in failed:
            print("  失败: {} — {}".format(name, detail))
        return 1
    return 0


if __name__ == "__main__":
    # 中途 Ctrl-C 也要把服务拉回来：留着停掉的 user-service，后面的验证全是假红
    try:
        code = main()
    except KeyboardInterrupt:
        code = 130
    finally:
        if installed and os.path.exists(AM_CONF_BAK):
            restore_config()
        if not container_running():
            print("  · 收尾：把 {} 拉回来".format(CONTAINER))
            docker("start", CONTAINER)
    sys.exit(code)
