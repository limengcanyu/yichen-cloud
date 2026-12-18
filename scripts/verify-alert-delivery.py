#!/usr/bin/env python3
"""告警链路端到端：停掉一个服务，告警要一路推到接收端；服务回来，告警要自动解除。

为什么需要这个（第八十四轮）：

仓库里已经有 `verify-alert.sh`，但它假设服务是 `scripts/start-all.sh` 在本机起的 jar 进程
（Prometheus 抓 `host.docker.internal:8203`，用 `stop-all.sh` 制造故障），进了容器就抓不到，
所以从来没进过 CI。CI 里关于告警只有 `promtool test rules`——那只验证**规则表达式算得对**，
完全不碰"Prometheus 真的评估了、Alertmanager 真的分组了、receiver 真的收到了"这三段。
中间任何一段断了（`alerting` 段写错、receiver 地址不通、容器解析不到宿主），
`promtool` 都是绿的。

判定（任一不满足即失败）：

    A 基线：Prometheus 里 inventory 的 up=1
    B 停掉 inventory 后，接收端在超时内收到 firing 的 YichenServiceDown
    C Alertmanager 的 /api/v2/alerts 里能看到这条告警
    D 拉回 inventory 后，接收端收到同一条告警的 resolved
    E 落盘内容里 alertname / instance / severity 三个 label 都在，且 instance 指向 inventory

另外打印（不判失败）：从停服务到收到 firing 的秒数、从恢复到收到 resolved 的秒数——
这两个数字决定了这条链路在 CI 里值不值得跑。

用法：
    python3 scripts/verify-alert-delivery.py

前置：整套 compose 起来（prometheus + alertmanager + 7 个服务）。脚本会停掉 inventory-service
再拉回来，跑完请确认它回到 healthy（脚本自己会等）。
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

PROM = os.environ.get("PROM", "http://127.0.0.1:9090")
AM = os.environ.get("AM", "http://127.0.0.1:9093")
SINK_PORT = int(os.environ.get("SINK_PORT", "9099"))
PROJECT = os.environ.get("COMPOSE_PROJECT", "yichen-cloud")
SERVICE = "inventory-service"
CONTAINER = "{}-{}-1".format(PROJECT, SERVICE)
INSTANCE_MATCH = ":8203"
ALERT_NAME = "YichenServiceDown"

# 触发链路要等：scrape 15s + for 1m + group_wait 10s，留足余量
TRIGGER_TIMEOUT = int(os.environ.get("TRIGGER_TIMEOUT", "210"))
# 恢复链路：scrape 15s 后 up=1，规则不再命中，Alertmanager 立即发 resolved
RESOLVE_TIMEOUT = int(os.environ.get("RESOLVE_TIMEOUT", "150"))
HEALTH_TIMEOUT = 180

results = []
sink_proc = None
out_path = None
stopped = False


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


def info(text):
    print("[INFO] {}".format(text))


def sh(*args, timeout=180):
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr)


def compose(*args, timeout=180):
    """调用 compose。继承当前环境，MYSQL_PORT 等插值变量与调用方保持一致。"""
    return sh("docker", "compose", "-f", os.environ.get("COMPOSE_FILE", "deploy/docker-compose.yml"), *args,
              timeout=timeout)


def http_get(url, timeout=10):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, ValueError):
        return None


def up_value():
    data = http_get("{}/api/v1/query?query=up{{job=\"yichen-services\",instance=~\".*{}\"}}".format(
        PROM, INSTANCE_MATCH.lstrip(":")))
    if not data or data.get("status") != "success":
        return None
    result = data["data"]["result"]
    if not result:
        return None
    return result[0]["value"][1]


def sink_alerts():
    """接收端落盘的每一条告警（按收到的顺序）。"""
    if not out_path or not os.path.exists(out_path):
        return []
    alerts = []
    with open(out_path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            for alert in payload.get("payload", {}).get("alerts", []):
                alerts.append(alert)
    return alerts


def wait_sink(status, timeout):
    """等接收端出现指定状态（firing / resolved）的这条告警；返回 (是否等到, 等待秒数)。"""
    started = time.time()
    while time.time() - started < timeout:
        for alert in sink_alerts():
            labels = alert.get("labels", {})
            if (alert.get("status") == status
                    and labels.get("alertname") == ALERT_NAME
                    and INSTANCE_MATCH in labels.get("instance", "")):
                return True, round(time.time() - started, 1)
        time.sleep(3)
    return False, round(time.time() - started, 1)


def sink_pid():
    """9099 上现在应答的是哪个 pid；没人应答返回 None。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:{}/".format(SINK_PORT), timeout=2) as resp:
            return json.loads(resp.read().decode("utf-8")).get("pid")
    except Exception:  # noqa: BLE001  拒连/超时/解析失败都算"没有"
        return None


def occupant_is_sink(pid):
    """占用 9099 的是不是我们的接收端——不是就别动（可能是别人的进程）。"""
    code, text = sh("ps", "-p", str(pid), "-o", "command=", timeout=10)
    return code == 0 and "alert-sink.py" in text


def start_sink():
    """起一个自己的接收端，且必须确认应答的就是这个进程。

    第九十三轮 CI 假红的根因：上一步（5xx 按接口报警）留下了接收端占着 9099，
    这里新起的进程 EADDRINUSE 直接退出，`urlopen` 却拿旧实例的 200 当成功——
    落盘文件一直是空的，B 断言"接收端没收到"就红了，看起来像告警链路断了。
    """
    global sink_proc, out_path
    out_path = os.path.join(tempfile.gettempdir(), "yichen-alert-delivery.jsonl")
    for attempt in range(2):
        open(out_path, "w", encoding="utf-8").close()
        sink_proc = subprocess.Popen(
            [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "alert-sink.py"),
             "--out", out_path, "--port", str(SINK_PORT)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(20):
            time.sleep(0.5)
            if sink_proc.poll() is not None:
                break
            if sink_pid() == sink_proc.pid:
                return True
        if sink_proc.poll() is None:
            sink_proc.kill()
        occupant = sink_pid()
        if attempt == 0 and occupant and occupant_is_sink(occupant):
            info("9099 被上一次运行的接收端占着（pid {}），接管后重起".format(occupant))
            os.kill(int(occupant), 9)
            time.sleep(1)
            continue
        if occupant:
            info("9099 被 pid {} 占着，不是 alert-sink.py，不动它".format(occupant))
        return False
    return False


def stop_sink():
    if sink_proc and sink_proc.poll() is None:
        sink_proc.terminate()
        try:
            sink_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            sink_proc.kill()


def container_health():
    code, text = sh("docker", "inspect", "-f", "{{.State.Health.Status}}", CONTAINER, timeout=30)
    return text.strip() if code == 0 else "missing"


def wait_healthy(timeout=HEALTH_TIMEOUT):
    started = time.time()
    while time.time() - started < timeout:
        if container_health() == "healthy":
            return True, round(time.time() - started, 1)
        time.sleep(3)
    return False, round(time.time() - started, 1)


def run():
    global stopped

    # ---------- A 基线 ----------
    value = up_value()
    if value == "1":
        ok("A 基线正常", "Prometheus 里 inventory 的 up=1（instance 含 {}）".format(INSTANCE_MATCH))
    else:
        bad("A 基线正常", "inventory 的 up={}（instance 含 {}）：先确认栈与 prometheus 都起来了".format(
            value, INSTANCE_MATCH))
        return

    if container_health() != "healthy":
        bad("A 基线正常", "容器 {} 不是 healthy（{}）：先恢复服务再验".format(CONTAINER, container_health()))
        return

    # ---------- 接收端 ----------
    if not start_sink():
        bad("B 停服务后收到 firing", "接收端没起来（:{}），没法验投递".format(SINK_PORT))
        return
    info("接收端已启动 :{}，落盘 {}".format(SINK_PORT, out_path))

    # ---------- B 停服务 → firing ----------
    code, text = compose("stop", SERVICE)
    if code != 0:
        bad("B 停服务后收到 firing", "compose stop 失败：{}".format(text.strip()[:200]))
        return
    stopped = True
    info("已停掉 {}，等 firing（最多 {} 秒）".format(SERVICE, TRIGGER_TIMEOUT))
    got, waited = wait_sink("firing", TRIGGER_TIMEOUT)
    if got:
        ok("B 停服务后收到 firing", "{} 秒后接收端收到 {}（{}）".format(waited, ALERT_NAME, INSTANCE_MATCH))
    else:
        bad(
            "B 停服务后收到 firing",
            "{} 秒内没收到：Prometheus 规则没命中，或 Alertmanager 推不到接收端"
            "（查 {} 的 alerting 段、alertmanager.yml 的 receiver 地址）".format(TRIGGER_TIMEOUT, PROM),
        )

    # ---------- C Alertmanager 也能看到 ----------
    data = http_get("{}/api/v2/alerts".format(AM))
    if data and any(ALERT_NAME == a.get("labels", {}).get("alertname") for a in data):
        ok("C Alertmanager 里有这条告警", "/api/v2/alerts 命中 {}".format(ALERT_NAME))
    else:
        bad("C Alertmanager 里有这条告警", "/api/v2/alerts 里没有 {}：规则没送到 Alertmanager".format(ALERT_NAME))

    # ---------- D 恢复 → resolved ----------
    code, text = compose("start", SERVICE)
    if code != 0:
        bad("D 恢复后收到 resolved", "compose start 失败：{}".format(text.strip()[:200]))
        return
    healthy, took = wait_healthy()
    stopped = False
    if healthy:
        info("{} 回到 healthy，用了 {} 秒".format(SERVICE, took))
    else:
        bad("D 恢复后收到 resolved", "{} 秒内没回到 healthy，后面的 resolved 不可信".format(HEALTH_TIMEOUT))
        return

    got, waited = wait_sink("resolved", RESOLVE_TIMEOUT)
    if got:
        ok("D 恢复后收到 resolved", "{} 秒后收到 resolved（send_resolved 生效）".format(waited))
    else:
        bad(
            "D 恢复后收到 resolved",
            "{} 秒内没收到 resolved：send_resolved 关着，或告警一直没解除".format(RESOLVE_TIMEOUT),
        )

    # ---------- E 落盘内容抽查 ----------
    # 只看这条告警：本地常有别的告警在 firing（例如 YichenRefundUnsettled 悬单），
    # 它的 label 里没有 instance，拿第一条来抽查会误报
    alerts = [a for a in sink_alerts() if a.get("labels", {}).get("alertname") == ALERT_NAME]
    labels = alerts[0].get("labels", {}) if alerts else {}
    missing = [key for key in ("alertname", "instance", "severity") if not labels.get(key)]
    if not alerts:
        bad("E 落盘内容完整", "接收端文件里一条告警都没有")
    elif missing:
        bad("E 落盘内容完整", "缺 label：{}（现有 {}）".format(missing, sorted(labels)))
    elif INSTANCE_MATCH not in labels.get("instance", ""):
        bad("E 落盘内容完整", "instance={} 不是 inventory".format(labels.get("instance")))
    else:
        ok(
            "E 落盘内容完整",
            "{}/{} 条投递；alertname={} instance={} severity={}".format(
                len(alerts), len(sink_alerts()),
                labels["alertname"], labels["instance"], labels["severity"]),
        )


def main():
    try:
        run()
    finally:
        stop_sink()
        if stopped:
            print("[INFO] 收尾：把 {} 拉回来".format(SERVICE))
            compose("start", SERVICE)
            wait_healthy()
    total = len(results)
    passed = sum(1 for good, _, _ in results if good)
    print("\n{} 项：{} 通过，{} 失败".format(total, passed, total - passed))
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())