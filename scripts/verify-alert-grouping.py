#!/usr/bin/env python3
"""分组键里写着 instance，可我们的告警根本没有 instance。

第九十三轮把断言挪到了接收端，于是能看到"一次 POST 里有几条告警"。同一次 5xx 故障只来了一页，
但那只证明了一条规则。真正该问的是：**分组键分得对不对外**。

`deploy/alertmanager/alertmanager.yml` 里写的是 `group_by: [alertname, instance]`：

- `YichenServiceDown` 是 `up == 0`，带 `instance`，分得开；
- 其余规则全是 `sum by (application)`，**没有 instance**——第二个键恒为空，
  于是"order-service 的 /orders 报 5xx"和"payment-service 的 /orders 报 5xx"被揉进同一页。
  一页里两个服务混着，值夜的人得自己挑哪条跟自己有关。

这个脚本用 Alertmanager 自己的 API 塞探针（不需要等 Prometheus 真的算出来），断言三件事：

A 准备：接管 9099 的接收端，清空落盘；
B 同一条规则、同一个服务、两个接口 → **一页**（`uri` 不在分组键里，合并是对的）；
C 同一条规则、两个服务 → **两页**（当前配置下这里会红，这就是要修的东西）；
D 同一个服务、两条规则 → **两页**（不同信号不揉在一页，故意的取舍）；
E 收到的每条告警都带着非空的 `application`——分组键里的值必须是真的；
F 探针过期后不再挂在 Alertmanager 里，不污染后面的步骤。

用法：
    python3 scripts/verify-alert-grouping.py

需要：Alertmanager 9093、接收端端口 9099 空闲或由本脚本接管。
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

AM = os.environ.get("AM", "http://127.0.0.1:9093")
SINK_PORT = int(os.environ.get("SINK_PORT", "9099"))
SINK_OUT = os.environ.get("SINK_OUT", "/tmp/yichen-grouping.jsonl")
# group_wait 是 10s：投完要等一轮才推；再留一点网络与调度余量
DISPATCH_TIMEOUT = int(os.environ.get("DISPATCH_TIMEOUT", "60"))
# 探针自己在 endsAt 到期后从 Alertmanager 消失
TTL_SECONDS = 45
SETTLE_SECONDS = 6  # 连续这么久没有新记录，认为这一轮推完了

results = []
own_sink = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def info(text):
    print("[INFO] {}".format(text))


def http(method, url, body=None, timeout=20):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else None


def sink_reply():
    try:
        with urllib.request.urlopen("http://127.0.0.1:{}/".format(SINK_PORT), timeout=2) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001  拒连/超时都算"没有"
        return None


def ensure_sink():
    """起自己的接收端，并核对应答的 pid 就是刚起的子进程（第九十三轮踩过端口被占的假成功）。"""
    reply = sink_reply()
    if reply and reply.get("pid"):
        try:
            os.kill(int(reply["pid"]), 9)
        except OSError:
            pass
        time.sleep(1)
    open(SINK_OUT, "w", encoding="utf-8").close()
    proc = subprocess.Popen(
        [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "alert-sink.py"),
         "--port", str(SINK_PORT), "--out", SINK_OUT],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(20):
        reply = sink_reply()
        if reply and reply.get("pid") == proc.pid:
            own_sink.append(proc.pid)
            return True
        if proc.poll() is not None:
            return False
        time.sleep(0.5)
    return False


def load_records():
    records = []
    try:
        with open(SINK_OUT, encoding="utf-8") as fp:
            for line in fp:
                line = line.strip()
                if line:
                    records.append(json.loads(line))
    except FileNotFoundError:
        pass
    return records


def probe_alerts(name, combos):
    """把若干组标签变成探针告警。

    显式列出来，不用笛卡尔积：第一版用 `applications × alertnames` 又拿 application 的
    下标挑 uri，结果"两个接口"只生成了**一条**告警——AssertionError 都没报，
    断言却把"本来就只有一条"读成"没合并"。两个维度都得逐条写才看得见。
    """
    starts = datetime.now(timezone.utc)
    ends = starts + timedelta(seconds=TTL_SECONDS)
    alerts = []
    for combo in combos:
        labels = {"severity": "warning", "probe": name}
        labels.update(combo)
        alerts.append({
            "labels": labels,
            "annotations": {"summary": "分组探针 {}".format(name)},
            "startsAt": starts.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "endsAt": ends.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "generatorURL": "http://verify-alert-grouping",
        })
    return alerts


def pages(name):
    """该探针被推送过的"页"，按页内容去重。

    `group_interval` 每 30 秒会把还没解除的组再推一遍，同一页会出现多次；
    数 POST 次数会把"重复推送"当成"分了多页"。一页的身份是里面那几条告警的标签。
    """
    found = {}
    for record in load_records():
        alerts = [a for a in record.get("payload", {}).get("alerts", [])
                  if a.get("labels", {}).get("probe") == name and a.get("status") == "firing"]
        if not alerts:
            continue
        key = tuple(sorted((a["labels"].get("alertname", ""), a["labels"].get("application", ""),
                            a["labels"].get("uri", "")) for a in alerts))
        found.setdefault(key, alerts)
    return list(found.values())


def wait_pages(name, timeout=DISPATCH_TIMEOUT):
    """等到这一轮的推送停下来（连续 SETTLE_SECONDS 没有新记录），返回分页结果。"""
    started = time.time()
    last = 0
    settled_at = None
    while time.time() - started < timeout:
        current = pages(name)
        if len(current) != last:
            last = len(current)
            settled_at = time.time()
        elif current and settled_at and time.time() - settled_at > SETTLE_SECONDS:
            return current
        time.sleep(2)
    return pages(name)


def still_known(name):
    """Alertmanager 里还能不能查到该探针（F 用）。"""
    try:
        alerts = http("GET", AM + "/api/v2/alerts") or []
    except Exception:  # noqa: BLE001
        return True
    return any(a.get("labels", {}).get("probe") == name for a in alerts)


def main():
    if not ensure_sink():
        bad("A 准备", "接收端 {} 起不来（端口被别的进程占着？）".format(SINK_PORT))
        return finish()
    ok("A 准备", "接收端就绪（:{} → {}）".format(SINK_PORT, SINK_OUT))

    # 探针用独立的 alertname：真实规则名会把三组探针串进同一个分组键，
    # 到时候分不清是谁多出来的页（第一版就踩了这个）。分组引擎只看 group_by 里那几个
    # 标签，而真实规则全是 `sum by (application)`、没有 instance——形状一致就够了。

    # B 同一规则、同一服务、两个接口：uri 不在分组键里，应该合并成一页
    http("POST", AM + "/api/v2/alerts",
         probe_alerts("case-b", [
             {"alertname": "YichenProbeGroupUri", "application": "yichen-order-service", "uri": "/orders"},
             {"alertname": "YichenProbeGroupUri", "application": "yichen-order-service", "uri": "/refunds"},
         ]))
    got = wait_pages("case-b")
    size = len(got[0]) if got else 0
    if len(got) == 1 and size == 2:
        ok("B 同服务同规则两个接口 → 一页", "一页 2 条（uri 不参与分组）")
    else:
        bad("B 同服务同规则两个接口 → 一页", "{} 页，首页 {} 条".format(len(got), size))

    # C 同一规则、两个服务：这是要修的那条——application 必须在分组键里
    http("POST", AM + "/api/v2/alerts",
         probe_alerts("case-c", [
             {"alertname": "YichenProbeGroupService", "application": "yichen-order-service"},
             {"alertname": "YichenProbeGroupService", "application": "yichen-payment-service"},
         ]))
    got = wait_pages("case-c")
    sizes = sorted(len(page) for page in got)
    if len(got) == 2 and sizes == [1, 1]:
        ok("C 同规则两个服务 → 两页", "两页各 1 条：{}".format(
            " / ".join(page[0]["labels"]["application"] for page in got)))
    else:
        detail = "{} 页，各页 {} 条".format(len(got), sizes)
        if len(got) == 1:
            detail += "；两个服务被揉进一页：{}".format(
                ", ".join(a["labels"].get("application", "?") for a in got[0]))
        bad("C 同规则两个服务 → 两页", detail)

    # D 同一个服务、两条规则：不同信号不揉在一页（故意的取舍）
    http("POST", AM + "/api/v2/alerts",
         probe_alerts("case-d", [
             {"alertname": "YichenProbeGroupRate", "application": "yichen-inventory-service"},
             {"alertname": "YichenProbeGroupUri", "application": "yichen-inventory-service"},
         ]))
    got = wait_pages("case-d")
    if len(got) == 2 and sorted(len(page) for page in got) == [1, 1]:
        ok("D 同服务两条规则 → 两页", "两条规则各一页，页里只有自己那条")
    else:
        bad("D 同服务两条规则 → 两页", "{} 页，各页 {} 条".format(
            len(got), [len(page) for page in got]))

    # E 分组键里的值必须是真的：每条告警都得带非空 application
    missing = [a["labels"].get("alertname", "?")
               for page in pages("case-b") + pages("case-c") + pages("case-d")
               for a in page if not a["labels"].get("application")]
    if missing:
        bad("E 每条都带 application", "{} 条缺 application：{}".format(len(missing), missing))
    else:
        ok("E 每条都带 application", "三组探针共 {} 条，application 都非空".format(
            sum(len(p) for p in pages("case-b") + pages("case-c") + pages("case-d"))))

    # F 探针别留下来污染后面的步骤
    deadline = time.time() + TTL_SECONDS + 60
    while time.time() < deadline and any(
            still_known(name) for name in ("case-b", "case-c", "case-d")):
        time.sleep(5)
    left = [name for name in ("case-b", "case-c", "case-d") if still_known(name)]
    if left:
        bad("F 探针已过期清理", "Alertmanager 里还挂着：{}".format(left))
    else:
        ok("F 探针已过期清理", "/api/v2/alerts 里查不到三组探针")

    return finish()


def finish():
    for pid in own_sink:
        try:
            os.kill(pid, 9)
        except OSError:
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
    sys.exit(main())
