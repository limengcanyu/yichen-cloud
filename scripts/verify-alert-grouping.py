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

import sink_guard
import tempfile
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
# 探针名带 pid：Alertmanager 对"同组同标签"的告警在 repeat_interval（1h）内只通知一次。
# 固定名的话，同一个 AM 上 1 小时内跑第二遍会一条都收不到、B/C/D 全判成"0 页"——
# 本地连续两次实测撞过。带上 pid 就是一批全新的告警，与上一轮无关。
RUN_ID = str(os.getpid())
CASE_B = "case-b-" + RUN_ID
CASE_C = "case-c-" + RUN_ID
CASE_D = "case-d-" + RUN_ID
CASES = (CASE_B, CASE_C, CASE_D)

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


def sink_procs(port):
    """这个端口上跑着的 alert-sink.py —— 通常是上一步留下的孤儿。

    只认命令行里同时有 `alert-sink.py` 和 `--port <port>` 的进程。别人的进程哪怕占着
    9099 也一律不碰：那是环境坏了，得报出来让人看，不该被脚本静默清掉。
    """
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,args="],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pids = []
    for line in out.splitlines():
        pid, _, args = line.strip().partition(" ")
        if not pid.isdigit():
            continue
        argv = args.split()
        if not argv or not os.path.basename(argv[0]).startswith("python"):
            continue
        # 必须"是 python 起的、且参数里恰好在 --port 后面跟着这个端口"。
        # 只按子串认会出人命：跑脚本的那条 `bash -c "... alert-sink.py --port 9099 ..."`
        # 也在 ps 列表里，第一版就杀了自己的父 shell（退出码 137，下条命令才东窗事发）。
        named = [a for a in argv if a.endswith("alert-sink.py")]
        if not named or "--port" not in argv:
            continue
        at = argv.index("--port")
        if len(argv) > at + 1 and argv[at + 1] == str(port):
            pids.append(int(pid))
    return pids


def port_owner(port):
    """尽力说清楚是谁占着这个端口。拿不到就返回空串——诊断代码不许把脚本搞挂。"""
    try:
        pids = subprocess.run(["lsof", "-nP", "-iTCP:{}".format(port), "-sTCP:LISTEN", "-t"],
                              capture_output=True, text=True, timeout=10).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return ""
    owners = []
    for pid in pids:
        if not pid.isdigit():
            continue
        try:
            cmd = subprocess.run(["ps", "-p", pid, "-o", "args="],
                                 capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            cmd = ""
        owners.append("pid {} {}".format(pid, cmd or "（命令行不可读）"))
    return "; ".join(owners)


def ensure_sink(rounds=3):
    """起接收端，并核对回话的 pid 就是子进程（九十三轮踩过假成功）。

    三处加固都来自第一百二十一轮 CI 上那次 A 挂（步骤 27，29 秒就退出）：
    一、先清掉自家留下的 alert-sink.py 孤儿（按命令行认，不按端口乱杀）；
    二、起不来时**把子进程的 stderr 打出来**——以前它进了 /dev/null，日志里只剩一句
        "端口被别的进程占着？"，等于没诊断；
    三、最多三轮。CI runner 慢的时候单轮 10 秒的等待不够。
    """
    err_path = os.path.join(tempfile.mkdtemp(prefix="yichen-grouping-sink-"), "sink.err")
    for attempt in range(1, rounds + 1):
        for pid in sink_procs(SINK_PORT):
            try:
                os.kill(pid, 9)
                info("清掉残留的接收端 pid={}".format(pid))
            except OSError:
                pass
        reply = sink_reply()
        if reply and reply.get("pid"):
            try:
                os.kill(int(reply["pid"]), 9)
            except OSError:
                pass
        time.sleep(1)
        open(SINK_OUT, "w", encoding="utf-8").close()
        with open(err_path, "wb") as err_fp:
            proc = subprocess.Popen(
                [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "alert-sink.py"),
                 "--port", str(SINK_PORT), "--out", SINK_OUT],
                stdout=subprocess.DEVNULL, stderr=err_fp)
        for _ in range(20):
            reply = sink_reply()
            if reply and reply.get("pid") == proc.pid:
                sink_guard.ensure(SINK_PORT, SINK_OUT, log_hint="sink 的 stdout/stderr 已丢弃", proc=proc)
                own_sink.append(proc.pid)
                return True
            if proc.poll() is not None:
                break
            time.sleep(0.5)
        try:
            tail = open(err_path, encoding="utf-8", errors="replace").read().strip().splitlines()[-2:]
        except OSError:
            tail = []
        info("接收端第 {} 次启动失败（退出码 {}）：{}".format(
            attempt, proc.poll(), " / ".join(tail) or "没有输出"))
    return False


def load_records():
    """读落盘记录，**半行要跳过**。

    sink 是一个进程写、这边另一个进程读，大载荷分几次 write 时读到截断的 JSON 很正常。
    以前这里直接 `json.loads`，第一百二十一轮 CI 上就是这么崩的：A 和 B 都过了、C 判页数
    时正撞上 sink 写一半，`JSONDecodeError` 把整个脚本带走（那一步 29 秒就红，日志里连
    结果行都没有）。半行不是错误数据，是"还没写完"——2 秒后下一次读会拿到完整行。
    """
    records = []
    try:
        with open(SINK_OUT, encoding="utf-8") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except ValueError:
                    continue
    except FileNotFoundError:
        pass
    # 哨兵行不能算进「接收到几条/几页」：它是我自己推的，不是链路送来的
    return sink_guard.strip_guard(records)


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
        detail = "接收端 {} 起不来".format(SINK_PORT)
        owner = port_owner(SINK_PORT)
        if owner:
            detail += "；占着它的是 {}".format(owner)
        bad("A 准备", detail)
        return finish()
    ok("A 准备", "接收端就绪（:{} → {}）".format(SINK_PORT, SINK_OUT))

    # 探针用独立的 alertname：真实规则名会把三组探针串进同一个分组键，
    # 到时候分不清是谁多出来的页（第一版就踩了这个）。分组引擎只看 group_by 里那几个
    # 标签，而真实规则全是 `sum by (application)`、没有 instance——形状一致就够了。

    # B 同一规则、同一服务、两个接口：uri 不在分组键里，应该合并成一页
    http("POST", AM + "/api/v2/alerts",
         probe_alerts(CASE_B, [
             {"alertname": "YichenProbeGroupUri", "application": "yichen-order-service", "uri": "/orders"},
             {"alertname": "YichenProbeGroupUri", "application": "yichen-order-service", "uri": "/refunds"},
         ]))
    got = wait_pages(CASE_B)
    size = len(got[0]) if got else 0
    if len(got) == 1 and size == 2:
        ok("B 同服务同规则两个接口 → 一页", "一页 2 条（uri 不参与分组）")
    else:
        bad("B 同服务同规则两个接口 → 一页", "{} 页，首页 {} 条".format(len(got), size))

    # C 同一规则、两个服务：这是要修的那条——application 必须在分组键里
    http("POST", AM + "/api/v2/alerts",
         probe_alerts(CASE_C, [
             {"alertname": "YichenProbeGroupService", "application": "yichen-order-service"},
             {"alertname": "YichenProbeGroupService", "application": "yichen-payment-service"},
         ]))
    got = wait_pages(CASE_C)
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
         probe_alerts(CASE_D, [
             {"alertname": "YichenProbeGroupRate", "application": "yichen-inventory-service"},
             {"alertname": "YichenProbeGroupUri", "application": "yichen-inventory-service"},
         ]))
    got = wait_pages(CASE_D)
    if len(got) == 2 and sorted(len(page) for page in got) == [1, 1]:
        ok("D 同服务两条规则 → 两页", "两条规则各一页，页里只有自己那条")
    else:
        bad("D 同服务两条规则 → 两页", "{} 页，各页 {} 条".format(
            len(got), [len(page) for page in got]))

    # E 分组键里的值必须是真的：每条告警都得带非空 application
    missing = [a["labels"].get("alertname", "?")
               for page in pages(CASE_B) + pages(CASE_C) + pages(CASE_D)
               for a in page if not a["labels"].get("application")]
    if missing:
        bad("E 每条都带 application", "{} 条缺 application：{}".format(len(missing), missing))
    else:
        ok("E 每条都带 application", "三组探针共 {} 条，application 都非空".format(
            sum(len(p) for p in pages(CASE_B) + pages(CASE_C) + pages(CASE_D))))

    # F 探针别留下来污染后面的步骤
    deadline = time.time() + TTL_SECONDS + 60
    while time.time() < deadline and any(
            still_known(name) for name in (CASE_B, CASE_C, CASE_D)):
        time.sleep(5)
    left = [name for name in (CASE_B, CASE_C, CASE_D) if still_known(name)]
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


def guarded():
    """兜住任何未预期异常：打印 traceback，但仍然给出结果行。

    CI 上崩过一次，日志只留 traceback、连 `结果: x/y` 都没有——监控脚本自己崩掉时，
    最该说清楚的是"崩在哪一项"，而不是让人从栈里找。
    """
    try:
        return main()
    except Exception as exc:  # noqa: BLE001  兜底就是它的职责
        import traceback
        traceback.print_exc()
        bad("Z 脚本未预期异常", "{}: {}".format(type(exc).__name__, exc))
        return finish()


if __name__ == "__main__":
    sys.exit(guarded())
