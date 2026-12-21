#!/usr/bin/env python3
"""一条消息到底多长，预算是按什么算的？（第一百一十八轮）

`--max-chars` 说"单条消息的字符预算"，钉钉那边校验的也是整条消息。可用它实测会发现：
预算只算了**告警块**，头行和尾行完全在账外。

    --max-chars 300，实发 665 字符

头行里塞的是上游 `group_by` 的标签，规则是"每个 key 取 40 字、**不限个数**"。
`group_by` 是 Alertmanager 那边配的，我们能改的只有渲染——不封顶就会超。

第二个坑在同一处：单条告警本身就超预算时（K8s 那种超长 instance），旧行为是
把这一条整块丢掉，于是整页只剩「【告警触发】共 1 条　…还有 1 条未展开」——
占了一次推送，一个字段都没给，读起来还像 bug。

判定（任一不满足即失败）：

    A 前置：适配器起来了，且 9100 上应答的是这个进程
    B 头行被长标签撑大时，整页仍 ≤ 预算（这一项对旧实现必红：实测 665 / 300）
    C 头行还在，且写的是真实的「共 N 条」——不许靠删头行省字符
    D 超长标签被截断且带省略号，长度 ≤ 120（TAG_MAX_CHARS）
    E 单条告警就超预算时，页面里仍有这条告警的关键行，并标「已截断」
    F 尾行的「还有 M 条未展开」与真实条数对得上
    G 预算压到 80（连块都放不下）时，页面仍 ≤ 80
    H 负向：把旧实现那个 665 字页面喂给判据，必须判红

用法：
    python3 scripts/verify-alert-message-budget.py

前置：无。脚本自己起 `alert-forward.py --dry-run --verbose --max-chars 300`，
不连 webhook、不碰容器。
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request

FORWARD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "alert-forward.py")
PORT = int(os.environ.get("FORWARD_PORT", "9100"))
BUDGET = 300

results = []
proc = None
log_path = None


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


def info(text):
    print("[INFO] {}".format(text))


def port_pid():
    r = subprocess.run(["lsof", "-nP", "-iTCP:{}".format(PORT), "-sTCP:LISTEN", "-t"],
                       capture_output=True, text=True)
    pids = [x.strip() for x in r.stdout.splitlines() if x.strip()]
    return int(pids[0]) if pids else None


def occupant_is_forward(pid):
    r = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
    return "alert-forward.py" in r.stdout


def start_forward(budget):
    global proc, log_path
    log_path = os.path.join(tempfile.gettempdir(), "yichen-message-budget.log")
    open(log_path, "w", encoding="utf-8").close()
    out = open(log_path, "a", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, FORWARD, "--dry-run", "--verbose", "--port", str(PORT),
         "--max-chars", str(budget)],
        stdout=out, stderr=subprocess.STDOUT,
    )
    for _ in range(20):
        time.sleep(0.5)
        if proc.poll() is not None:
            return False
        if port_pid() == proc.pid:
            return True
    return False


def stop_forward():
    global proc
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        proc = None
    time.sleep(0.5)


def alert(name="YichenServiceDown", description="服务连续 1 分钟无法采集指标。"):
    return {
        "status": "firing",
        "labels": {"alertname": name, "application": "yichen-order-service",
                   "instance": "order-service:8204", "severity": "critical"},
        "annotations": {"summary": "order-service:8204 已下线", "description": description},
        "startsAt": "2026-12-21T07:06:23Z",
        "endsAt": "0001-01-01T00:00:00Z",
    }


def push(alerts, group_labels):
    payload = {
        "receiver": "budget-probe",
        "status": "firing",
        "alerts": alerts,
        "groupLabels": group_labels,
        "commonLabels": {},
        "commonAnnotations": {},
        "version": "4",
    }
    req = urllib.request.Request(
        "http://127.0.0.1:{}/alert".format(PORT),
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status


def read_log():
    with open(log_path, encoding="utf-8") as fp:
        return fp.read()


def wait_pages(count, timeout=20):
    """等到日志里出现 count 个「【告警触发】」，返回切好的页面列表。"""
    deadline = time.time() + timeout
    text = ""
    while time.time() < deadline:
        text = read_log()
        if text.count("【告警触发】") >= count:
            time.sleep(0.4)
            text = read_log()
            return split_pages(text)
        time.sleep(0.3)
    return split_pages(text)


def split_pages(text):
    """一页 = 从「【告警触发】」到下一个「【」或 [forward] 日志行之前。"""
    pages = []
    chunks = text.split("【告警触发】")
    for chunk in chunks[1:]:
        body = chunk.split("[forward]")[0]
        body = body.split("【告警恢复】")[0]
        pages.append(("【告警触发】" + body).strip())
    return pages


def check_budget(page, budget):
    return len(page) <= budget


def run():
    global proc
    old = port_pid()
    if old and occupant_is_forward(old):
        info("9100 被上一次的适配器占着（pid {}），接管".format(old))
        os.kill(old, 9)
        time.sleep(1)
        old = port_pid()
    if old:
        bad("A 前置", "9100 被 pid {} 占着，不是 alert-forward.py，不动它".format(old))
        return
    if not start_forward(BUDGET):
        bad("A 前置", "适配器没起来（见 {}）".format(log_path))
        return
    ok("A 前置", "适配器起来了（--max-chars {}）".format(BUDGET))

    # B/C/D/F：8 个长标签把头顶穿
    long_labels = {"alertname": "YichenServiceDown"}
    for i in range(8):
        long_labels["k{}".format(i)] = "v" * 40
    push([alert(), alert()], long_labels)
    pages = wait_pages(1)
    page = pages[0] if pages else ""
    print("[INFO] 页 1 长度 {}，预算 {}".format(len(page), BUDGET))

    if page and check_budget(page, BUDGET):
        ok("B 头行被长标签撑大时，整页仍不超预算", "{} ≤ {}".format(len(page), BUDGET))
    else:
        bad("B 整页超预算", "{} > {}（旧实现这里会是 665 左右）".format(len(page), BUDGET))

    if page.startswith("【告警触发】共 2 条"):
        ok("C 头行还在，条数是真实的", page.splitlines()[0][:60])
    else:
        bad("C 头行不对", "第一行读到 {}".format(page.splitlines()[0][:80] if page else "空"))

    head = page.splitlines()[0] if page else ""
    tag_len = len(head.split(" · ", 1)[1]) if " · " in head else 0
    if head.endswith("…") and tag_len <= 120:
        ok("D 长标签被截断且带省略号", "标签段 {} 字（上限 120）".format(tag_len))
    else:
        bad("D 标签没截断", "标签段 {} 字，结尾是不是省略号：{}".format(tag_len, head.endswith("…")))

    if "还有 1 条未展开（本页共 2 条）" in page:
        ok("F 尾行的未展开条数与真实条数对得上", "共 2 条，展开 1 条，还有 1 条")
    else:
        bad("F 尾行对不上", "页面里找不到「还有 1 条未展开（本页共 2 条）」")

    # E：单条就超预算
    push([alert(description="很长的描述" * 200)], {"alertname": "YichenServiceDown"})
    pages2 = wait_pages(2)
    page2 = pages2[-1] if pages2 else ""
    print("[INFO] 页 2 长度 {}，预算 {}".format(len(page2), BUDGET))
    has_key = "YichenServiceDown" in page2
    has_trim = "已截断" in page2
    if page2 and check_budget(page2, BUDGET) and has_key and has_trim:
        ok("E 单条就超预算时给出截断版，而不是空页", "{} ≤ {}，含告警名与「已截断」".format(
            len(page2), BUDGET))
    else:
        bad("E 单条超预算时页面没信息", "长度={} 含告警名={} 含已截断={}：{}".format(
            len(page2), has_key, has_trim, page2.replace("\n", " / ")[:120]))

    # G：预算压到 80
    stop_forward()
    if not start_forward(80):
        bad("G 前置", "预算 80 起适配器失败")
    else:
        push([alert()], {"alertname": "YichenServiceDown"})
        pages3 = wait_pages(1)
        page3 = pages3[0] if pages3 else ""
        if page3 and check_budget(page3, 80):
            ok("G 预算 80 也不超", "{} ≤ 80：{}".format(len(page3), page3.replace("\n", " / ")[:60]))
        else:
            bad("G 预算 80 时超了", "{} 字：{}".format(len(page3), page3.replace("\n", " / ")[:80]))

    # H：负向（纯函数）
    legacy = "【告警触发】共 2 条 · " + " · ".join(
        "k{}=v".format(i) * 1 + "v" * 40 for i in range(8)) + "\n\n" + ("块" * 100)
    if not check_budget(legacy, BUDGET):
        ok("H 负向：旧实现那种页面会被判红", "{} 字 > 预算 {}".format(len(legacy), BUDGET))
    else:
        bad("H 负向没打中", "{} 字竟然判过".format(len(legacy)))


def finish():
    stop_forward()
    passed = sum(1 for r in results if r[0])
    print()
    print("==== 结果：{}/{} 通过 ====".format(passed, len(results)))
    if passed != len(results):
        sys.exit(1)


if __name__ == "__main__":
    try:
        run()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        bad("脚本异常", "见上面的 traceback")
    finally:
        finish()
