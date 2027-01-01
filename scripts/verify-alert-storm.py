#!/usr/bin/env python3
"""一次故障风暴，群里到底收几条消息。

127 把"一条告警从停服务到出现在群里"拆成了四段账（scrape / for / group_wait），
128 补上了"Prometheus 自己算规则"那段。两笔账都是**一条**告警的账。

真实故障不长这样：网关挂了，同时会碰出 5xx、积压、下游超时一串告警；
七台机器一起抖，就是几十条。这时候群里是什么样，前面几轮都没量过。

答案由 Alertmanager 的 group_by 决定，不由告警条数决定：

  组按 [alertname, application, instance] 分
  三十条落在三十个组里 → 三十次 webhook → 适配器发三十条消息（刷屏）
  三十条落在同一个组里 → 一次 webhook → 一条消息，但默认 4500 字符只装得下
    二十条，另外十条只留一句「还有 10 条未展开（本页共 30 条）」

所以这不是"配错了"，是一个两难：分组越细越吵、越粗越容易丢内容。
这个脚本把两头都量出来，给出具体数字，并钉住"两边都不能失控"的界限。

九项：
  A1/A2  三十条 × 三个分组键 → 30 个组，接收端落盘 30 次
  B1/C1  适配器收到 30 次、投递 30 次（= 群里 30 条消息）
  E1     注入到第一条落盘 ≤ 30 秒（group_wait 10s + 子路由 5s）
  D1/D2  同样三十条挤进同一个组 → 1 个组、只落盘 1 次
  D3/D4  那一条展开 20 条、4012 字符（上限 4500），另 10 条只留一句
          「还有 10 条未展开（本页共 30 条）」——丢的必须写出来，且不超过一半

只读 Alertmanager 的 API，不改任何配置；两个接收端由本脚本自己起、自己收。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sink_guard

AM = "http://127.0.0.1:9093"

ROOT = Path(__file__).resolve().parent.parent
SINK_PORT = 9099
FWD_PORT = 9100
BATCH = 30
GROUP_KEYS = ("alertname", "application", "instance")
DEFAULT_MAX_CHARS = 4500
TOTAL = 9  # A1 A2 B1 C1 E1 D1 D2 D3 D4
HIDDEN_RE = re.compile(r"还有 (\d+) 条未展开（本页共 (\d+) 条）")
SERVICES = [
    ("gateway", "gateway:8088"),
    ("auth", "auth:8200"),
    ("user-service", "user-service:8201"),
    ("product-service", "product-service:8202"),
    ("inventory-service", "inventory-service:8203"),
    ("order-service", "order-service:8204"),
]
ALERTS = [
    "YichenServiceDown",
    "YichenApi5xxRatioHigh",
    "YichenApiP99Slow",
    "YichenOrderBacklogHigh",
    "YichenQueryJobStalled",
    "YichenSchedulerPaused",
]

failures: list[str] = []


def ok(tag: str, msg: str) -> None:
    print(f"  [OK  ] {tag} {msg}")


def bad(tag: str, msg: str) -> None:
    failures.append(f"{tag} {msg}")
    print(f"  [FAIL] {tag} {msg}")


def info(msg: str) -> None:
    print(f"  [    ] {msg}")


def http(method: str, url: str, body: object = None, timeout: float = 10.0):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode() or "{}"
        return resp.status, raw


def port_busy(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def require_free(port: int, label: str) -> None:
    """端口被占就红，绝不 kill。理由见 docs/design/port-guard.md（本脚本一直是对的）。"""
    if port_busy(port):
        raise SystemExit(f"端口 {port}（{label}）被占用，先看是谁再决定：\n"
                         f"  lsof -nP -iTCP:{port} -sTCP:LISTEN -t\n 确认那是上一轮的残留再 kill；本脚本不会替你杀进程。")


def wait_http(port: int, path: str = "/", timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            http("GET", f"http://127.0.0.1:{port}{path}", timeout=2)
            return True
        except Exception:
            time.sleep(0.2)
    return False


def start_sink(out: Path, log: Path) -> subprocess.Popen:
    fh = log.open("w")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts/alert-sink.py"),
         "--port", str(SINK_PORT), "--out", str(out)],
        stdout=fh, stderr=subprocess.STDOUT,
    )
    if not wait_http(SINK_PORT, "/"):
        proc.kill()
        raise SystemExit("接收端起不来，看 " + str(log))
    # 尺子自证：这个端口的接收端得真能记下一条，后面「落盘几次」才算得出来。
    # 本脚本的判据都按 labels.run == 本轮记号 过滤（sink_records），哨兵不带 run，
    # 不会混进 A2/D2 的数里。
    sink_guard.ensure(SINK_PORT, out=str(out), proc=proc, log_hint=str(log))
    return proc


def start_forward(log: Path, dedupe: Path, extra: str = "") -> subprocess.Popen:
    fh = log.open("w")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts/alert-forward.py"),
         "--port", str(FWD_PORT),
         "--feishu", "http://127.0.0.1:9/void",
         "--dedupe-file", str(dedupe),
         "--dry-run"] + shlex.split(extra),
        stdout=fh, stderr=subprocess.STDOUT,
    )
    if not wait_http(FWD_PORT, "/"):
        proc.kill()
        raise SystemExit("适配器起不来，看 " + str(log))
    return proc


def iso(offset_seconds: int) -> str:
    t = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def make_batch(run: str, same_group: bool) -> list[dict]:
    """same_group=False：三个分组键都不同 → BATCH 个组。
    same_group=True：三个分组键全相同 → 1 个组装着 BATCH 条。

    instance 用假的 `storm-<run>-N:端口`，不是真实服务名。理由是两条：
    一是 `instance` 在 group_by 里，instance 唯一就意味着组唯一，AM 当新组、走
    group_wait 现推；用真实 instance 会撞进上一轮留下的老组，要等 group_interval
    30 秒，测出来的"几秒到"就不是这个组的首次推送了。二是不去碰真实服务那 7 个组
    的通知节奏——它们正被别的脚本盯着。
    """
    out = []
    for i in range(BATCH):
        name = "YichenServiceDown" if same_group else ALERTS[i % len(ALERTS)]
        app = "gateway" if same_group else SERVICES[i % len(SERVICES)][0]
        host = (f"storm-{run}-x:8200" if same_group
                else f"storm-{run}-{i}:{8200 + i}")
        out.append({
            "labels": {
                "alertname": name,
                "application": app,
                "instance": host,
                "bot": "true",
                "severity": "critical",
                "run": run,
                "seq": str(i),
            },
            "annotations": {
                "summary": f"{app} 已下线（风暴第 {i} 条）",
                "description": f"编号 {i} 的服务 {host} 连续 1 分钟无法采集指标，"
                               "这是在验证一次风暴会给群里推多少条消息。",
            },
            "startsAt": iso(0),
            "endsAt": iso(600),
            "generatorURL": "http://localhost:9090/graph",
        })
    return out


def push(alerts: list[dict]) -> None:
    code, _ = http("POST", f"{AM}/api/v2/alerts", alerts)
    if code not in (200, 202):
        raise SystemExit(f"注入失败 HTTP {code}")


def groups_of(run: str) -> int:
    """组的 labels 里只有 group_by 的三个键，没有 run——按组内告警的标签认人。

    同一个组在 `/alerts/groups` 里按 receiver 各出现一次（receivers 字段恒为 null），
    所以按组标签去重，否则一条告警会被数成两条（local-sink + group-bot）。
    """
    _, raw = http("GET", f"{AM}/api/v2/alerts/groups")
    seen = set()
    for g in json.loads(raw or "[]"):
        mine = [a for a in (g.get("alerts") or [])
                if (a.get("labels") or {}).get("run") == run]
        if mine:
            labels = g.get("labels") or {}
            seen.add((labels.get("alertname"), labels.get("application"),
                      labels.get("instance")))
    return len(seen)


def wait_groups(run: str, want: int, timeout: float) -> int:
    deadline = time.time() + timeout
    last = 0
    while time.time() < deadline:
        last = groups_of(run)
        if last >= want:
            return last
        time.sleep(0.5)
    return last


def count_lines(path: Path, needle: str) -> int:
    if not path.exists():
        return 0
    return sum(1 for line in path.read_text(errors="ignore").splitlines() if needle in line)


def sink_records(path: Path, run: str) -> int:
    if not path.exists():
        return 0
    n = 0
    for line in path.read_text(errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        alerts = rec.get("payload", {}).get("alerts") or []
        if any((a.get("labels") or {}).get("run") == run for a in alerts):
            n += 1
    return n


def wait_count(fn, want: int, timeout: float) -> int:
    deadline = time.time() + timeout
    got = 0
    while time.time() < deadline:
        got = fn()
        if got >= want:
            return got
        time.sleep(0.5)
    return got


def page_chars(log: Path, needle: str) -> int:
    """量"这一页"多少字符。用告警正文里的 instance 名（storm-<run>-x:8200）
    定位那一页，再往上找最近的"收到 firing"、往下到下一行日志，中间就是整页正文。
    按条数去找不行：真实告警也在响，日志里会混进别人的"收到 firing N 条"。"""
    if not log.exists():
        return 0
    lines = log.read_text(errors="ignore").splitlines()
    hit = None
    for i, line in enumerate(lines):
        if needle in line:
            hit = i
    if hit is None:
        return 0
    start = 0
    for i in range(hit, -1, -1):
        if "收到 firing" in lines[i]:
            start = i + 1
            break
    total = 0
    for line in lines[start:]:
        if line.startswith("[forward]"):
            break
        total += len(line)
    return total


def hidden_from_log(log: Path, needle: str) -> tuple[int, int]:
    """从适配器渲染的那一页里读"…还有 N 条未展开（本页共 M 条）"。
    这是"分组粗但预算不够"唯一诚实的证据：AM 推来 30 条，群里只看到 8 条。"""
    if not log.exists():
        return 0, 0
    lines = log.read_text(errors="ignore").splitlines()
    hit = None
    for i, line in enumerate(lines):
        if needle in line:
            hit = i
    if hit is None:
        return 0, 0
    start = 0
    for i in range(hit, -1, -1):
        if "收到 firing" in lines[i]:
            start = i + 1
            break
    body = []
    for line in lines[start:]:
        if line.startswith("[forward]"):
            break
        body.append(line)
    m = HIDDEN_RE.search("\n".join(body))
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def max_chars_of(fwd_args: str) -> int:
    """适配器实际生效的字符上限：从给它的参数里解析，别拿脚本里的常量当准。"""
    parts = shlex.split(fwd_args)
    for i, p in enumerate(parts):
        if p == "--max-chars" and i + 1 < len(parts):
            return int(parts[i + 1])
        if p.startswith("--max-chars="):
            return int(p.split("=", 1)[1])
    return DEFAULT_MAX_CHARS


def resolve(run: str, same_group: bool) -> None:
    """把本批告警标成已恢复，别让它 600 秒后自己过期、再往两个已经不存在的
    接收端重投一轮 resolved。"""
    try:
        batch = make_batch(run, same_group)
        for a in batch:
            a["endsAt"] = iso(-1)
            a["startsAt"] = iso(-120)
        push(batch)
    except Exception as exc:
        info(f"收尾清理 {run} 失败（不影响结论）：{exc}")


def rendered_alerts(log: Path, run: str) -> int:
    """同组反证里那条消息实际渲染了几条：适配器把整页文本打在日志里，
    页脚会写"共 N 条"之类；取所有 `共 N 条` 的最大值。"""
    if not log.exists():
        return 0
    text = log.read_text(errors="ignore")
    nums = [int(m) for m in re.findall(r"共\s*(\d+)\s*条", text)]
    return max(nums) if nums else 0


def main() -> int:
    global AM
    ap = argparse.ArgumentParser()
    ap.add_argument("--am", default=os.getenv("AM", "http://127.0.0.1:9093"))
    ap.add_argument("--wait", type=float, default=40.0, help="等首条落盘的上限（秒）")
    ap.add_argument("--keep-logs", action="store_true")
    ap.add_argument("--fwd-args", default="",
                    help="给适配器的额外参数（反证用，如 '--max-chars 1200'）")
    args = ap.parse_args()
    AM = args.am.rstrip("/")

    try:
        http("GET", f"{AM}/api/v2/status", timeout=3)
    except Exception as exc:
        raise SystemExit(f"Alertmanager 不可达（{AM}）：{exc}")

    require_free(SINK_PORT, "接收端")
    require_free(FWD_PORT, "适配器")

    out = Path("/tmp/yichen-storm.jsonl")
    sink_log = Path("/tmp/yichen-storm-sink.log")
    fwd_log = Path("/tmp/yichen-storm-fwd.log")
    dedupe = Path("/tmp/yichen-storm-dedupe.json")
    for p in (out, dedupe):
        if p.exists():
            p.unlink()

    sink = fwd = None
    try:
        sink = start_sink(out, sink_log)
        fwd = start_forward(fwd_log, dedupe, args.fwd_args)
        stamp = datetime.now().strftime("%H%M%S")

        # ---------- A/B/C：三十条落在三十个组 ----------
        run1 = f"storm-split-{stamp}"
        print(f"\nA 三十条 × 三个分组键（run={run1}）")
        t0 = time.time()
        # 取基线：这时 AM 里还有真在响的告警（比如本地没起的服务），它们的刷新
        # 也会让适配器打日志，不减掉就会把"别人的消息"算成本次风暴的战果。
        base_recv = count_lines(fwd_log, "收到 firing")
        base_deliv = count_lines(fwd_log, "已投递")
        push(make_batch(run1, same_group=False))
        first = 0.0
        deadline = time.time() + args.wait
        while time.time() < deadline and not first:
            if sink_records(out, run1) > 0:
                first = time.time() - t0
            else:
                time.sleep(0.2)
        per = wait_groups(run1, BATCH, args.wait)
        (ok, bad)[0 if per >= BATCH else 1](
            "A1", f"Alertmanager 里 {per} 个组（三个分组键都不同 → 一条一个组）")

        got = wait_count(lambda: sink_records(out, run1), BATCH, args.wait)
        (ok if got >= BATCH else bad)(
            "A2", f"接收端落盘 {got} 次（每组一次推送，没有跨请求合并）")

        got_fwd = wait_count(lambda: count_lines(fwd_log, "收到 firing"),
                             base_recv + BATCH, args.wait) - base_recv
        delivered = wait_count(lambda: count_lines(fwd_log, "已投递"),
                               base_deliv + BATCH, args.wait) - base_deliv

        print("\nB 群里收到几条")
        (ok if got_fwd >= BATCH else bad)(
            "B1", f"适配器收到 {got_fwd} 次推送（本批 {BATCH} 组，已扣掉基线）")
        (ok if delivered >= BATCH else bad)(
            "C1", f"适配器投递 {delivered} 次（本批 {BATCH} 条各占一条；"
                  "余下的是当时真在响的告警每 30 秒刷新）")
        (ok if 0 < first <= 30 else bad)(
            "E1", f"注入到第一条落盘 {first:.1f}s（上限 30s：group_wait 10s + 子路由 5s）")

        # ---------- D：同样三十条挤进同一个组 ----------
        run2 = f"storm-merge-{stamp}"
        print(f"\nD 三十条挤进同一个组（run={run2}）")
        push(make_batch(run2, same_group=True))
        per2 = wait_groups(run2, 1, args.wait)
        (ok, bad)[0 if per2 == 1 else 1](
            "D1", f"Alertmanager 里 {per2} 个组（三个分组键全相同 → 三十条收成 1 组）")
        got2 = wait_count(lambda: sink_records(out, run2), 1, args.wait * 2)
        per_group = 0
        if out.exists():
            for line in out.read_text(errors="ignore").splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                alerts = rec.get("payload", {}).get("alerts") or []
                mine = [a for a in alerts if (a.get("labels") or {}).get("run") == run2]
                if mine:
                    per_group = max(per_group, len(mine))
        (ok if 1 <= got2 <= 2 else bad)(
            "D2", f"接收端只落盘 {got2} 次"
                  "（30 条挤一次推送；同组后续变化要等 group_interval 30s）")
        hidden, total_shown = hidden_from_log(fwd_log, f"storm-{run2}")
        # 判据不是"必须全部展开"——默认 4500 字符就是装不下 30 条，硬要求全展开等于
        # 要求改配置。要求的是两件事：一、丢的部分必须在消息里写出来（本页共 N 条），
        # 让人知道少了；二、丢的不能超过一半（超过一半就不是"摘要"了，是"看不见"）。
        stated = total_shown if hidden else per_group
        lost_share = hidden / per_group if per_group else 1.0
        tail = (f"、并写明「还有 {hidden} 条未展开（本页共 {total_shown} 条）」"
                if hidden else "、一条没少")
        good_d3 = stated == per_group and lost_share <= 0.5
        (ok, bad)[0 if good_d3 else 1](
            "D3", f"AM 推来 {per_group} 条，这一页展开 {per_group - hidden} 条{tail}"
                  f"（丢 {lost_share:.0%}，上限 50%）")
        chars = page_chars(fwd_log, f"storm-{run2}")
        budget = max_chars_of(args.fwd_args)
        room = budget - chars
        (ok, bad)[0 if 0 < chars < budget else 1](
            "D4", f"这一页 {chars} 字符（适配器上限 {budget}），余量 {room} 字符"
                  + (f" ≈ 还能再装 {room * BATCH // chars} 条" if chars and room > 0 else ""))

        print("\nE 两头的代价")
        stray = max(0, delivered - BATCH)
        info(f"分组细：30 条 → 30 条消息（另有真实告警刷新 {stray} 次），"
             f"最慢一条 {first:.1f}s 到")
        if hidden:
            info(f"分组粗：30 条 → 1 条消息，但只展开 {per_group - hidden} 条"
                 f"（{chars} 字符 / 上限 {budget}），少了 {hidden} 条")
        else:
            info(f"分组粗：30 条 → 1 条消息、{chars} 字符（上限 {budget}），再多 "
                 f"{-(-room * BATCH // chars) if chars and room > 0 else 0} 条就撞上预算开始截断")
    finally:
        for run, merged in ((locals().get("run1"), False), (locals().get("run2"), True)):
            if run:
                resolve(run, merged)
        for proc in (fwd, sink):
            if proc and proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        if not args.keep_logs:
            pass

    print()
    if failures:
        print(f"结果：{len(failures)} 项不通过")
        for f in failures:
            print("  - " + f)
        return 1
    print(f"结果：{TOTAL} 项全部通过")
    return 0


if __name__ == "__main__":
    AM = "http://127.0.0.1:9093"
    sys.exit(main())
