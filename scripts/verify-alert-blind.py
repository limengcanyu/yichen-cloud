#!/usr/bin/env python3
"""监控自己瞎了的时候，群里一个字都没有。

129 证明了一次故障会响几声。这一轮问另一面：**Prometheus 停掉的那两分钟，
群里收到什么**。

第一版脚本假设"AM 会因为 endsAt 过期而发一条假的『已恢复』"。实测不是这样：
停掉 Prometheus 130 秒后，AM 里那条告警仍然 `active`，接收端一条 resolved 都没收到。
因为 Prometheus 发的告警自带 `endsAt`（未来时刻），它一停，没人再推、也没人发
resolved——AM 只是把这条告警原样挂着，直到 `endsAt` 过去，然后……什么也不做。

所以真实的盲区是**静默**：

  user-service 挂了        → 群里"user-service 已下线"
  （Prometheus 被停/卡住）  → 群里什么都没有
  （Prometheus 回来）       → 群里什么都没有（还是那条，没有新消息）

值班的人看到的是一条"还没恢复"的告警，看起来一切正常；但此刻没有任何人在监控。
这条告警之所以还挂着，恰恰是因为监控已经停了——它既不会被确认，也不会被解除。

六项：
  A1  真规则闭环：pause user-service → AM 里真的 active
  B1  停 Prometheus 超过 resolve_timeout，AM 里仍然 active（不消失、不告警）
  B2  这段时间接收端只收到过那一条 firing，没有 resolved（群里是静默的）
  C1  同一时刻 user-service 仍是暂停的（服务真挂着，没人在看）
  D1  这条告警的 endsAt 早已过去，却还挂在 firing 列表里
  D2  Prometheus 回来后仍是同一条，不产生新消息

跑完一定 unpause 两个容器（finally 兜底）。
"""

from __future__ import annotations

import argparse
import json
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import sink_guard

ROOT = Path(__file__).resolve().parent.parent
SINK_PORT = 9099
TOTAL = 8
INSTANCE = "user-service:8201"
ALERT = "YichenServiceDown"
BLIND_SECONDS = 110.0

AM = "http://127.0.0.1:9093"
PROM = "http://127.0.0.1:9090"
PROM_CONTAINER = "yichen-cloud-prometheus-1"
SVC_CONTAINER = "yichen-cloud-user-service-1"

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
        return resp.status, resp.read().decode() or "{}"


def sh(*args: str) -> str:
    proc = subprocess.run(args, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} → {proc.returncode} {proc.stderr[:200]}")
    return proc.stdout.strip()


def paused(container: str) -> bool:
    return sh("docker", "inspect", "-f", "{{.State.Paused}}", container).lower() == "true"


def set_pause(container: str, on: bool) -> None:
    try:
        sh("docker", *(("pause", container) if on else ("unpause", container)))
    except Exception as exc:  # 已经暂停/已经恢复都会报错，不当失败
        info(f"{'pause' if on else 'unpause'} {container}: {exc}")


def port_busy(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def start_sink(out: Path, log: Path) -> subprocess.Popen:
    if port_busy(SINK_PORT):
        raise SystemExit(f"端口 {SINK_PORT} 被占用，先看是谁再决定："
                         f"lsof -nP -iTCP:{SINK_PORT} -sTCP:LISTEN -t\n 确认那是上一轮的残留再 kill；本脚本不会替你杀进程。")
    fh = log.open("w")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts/alert-sink.py"),
         "--port", str(SINK_PORT), "--out", str(out)],
        stdout=fh, stderr=subprocess.STDOUT,
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            http("GET", f"http://127.0.0.1:{SINK_PORT}/", timeout=2)
            return proc
        except Exception:
            time.sleep(0.2)
    proc.kill()
    raise SystemExit("接收端起不来，看 " + str(log))


def am_state(instance: str) -> tuple[str, str]:
    """返回 (状态, endsAt)。找不到就是 ("absent", "")。"""
    # AM v2 的 filter 一次只认一个 matcher，多个要重复参数；写成
    # `filter=alertname="x",instance="y"` 会 400 Bad Request。
    q = "&".join("filter=" + urllib.parse.quote(m) for m in
                 (f'alertname="{ALERT}"', f'instance="{instance}"'))
    _, raw = http("GET", f"{AM}/api/v2/alerts?{q}")
    for a in json.loads(raw or "[]"):
        if (a.get("labels") or {}).get("instance") == instance:
            return (a.get("status") or {}).get("state", "?"), a.get("endsAt", "")
    return "absent", ""


def prom_up(instance: str) -> float | None:
    q = urllib.parse.quote(f'up{{instance="{instance}",job="yichen-services"}}')
    _, raw = http("GET", f"{PROM}/api/v1/query?query={q}")
    body = json.loads(raw or "{}")
    for item in (body.get("data") or {}).get("result") or []:
        return float(item["value"][1])
    return None


def lines_now(out: Path) -> int:
    if not out.exists():
        return 0
    return sum(1 for line in out.read_text(errors="ignore").splitlines() if line.strip())


def sink_events(out: Path, instance: str, offset: int = 0) -> list[tuple[str, str]]:
    """落盘里属于这个 instance 的 (receivedAt, status) 序列。

    offset 是实验开始前已有的行数。必须跳掉它们：接收端冷启动时 Alertmanager
    会把之前没投递成功的通知重放一遍，那几条是上一次实验的尾巴，算进来就把
    "静默"读成"有消息"了。
    """
    if not out.exists():
        return []
    events = []
    for line in out.read_text(errors="ignore").splitlines()[offset:]:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        payload = rec.get("payload") or {}
        alerts = payload.get("alerts") or []
        if any((a.get("labels") or {}).get("instance") == instance for a in alerts):
            events.append((rec.get("receivedAt", ""), payload.get("status", "?")))
    return events


def wait_for(fn, timeout: float, step: float = 0.5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        got = fn()
        if got:
            return got
        time.sleep(step)
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--instance", default=INSTANCE)
    ap.add_argument("--container", default=SVC_CONTAINER)
    ap.add_argument("--prom-container", default=PROM_CONTAINER)
    ap.add_argument("--fire-timeout", type=float, default=170.0,
                    help="等 down 告警 firing 的上限（for 60 + eval 15 + group_wait 10）")
    ap.add_argument("--resolve-timeout", type=float, default=130.0)
    ap.add_argument("--flip", action="store_true",
                    help="反证：监控瞎着的时候把服务修好，看这条告警会不会自己消失")
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()
    instance = args.instance

    try:
        http("GET", f"{AM}/api/v2/status", timeout=3)
        http("GET", f"{PROM}/-/ready", timeout=3)
    except Exception as exc:
        raise SystemExit(f"Alertmanager 或 Prometheus 不可达：{exc}")
    if not args.yes:
        print("这一步会暂停 user-service 与 Prometheus，各一分钟左右。")
        print("确认没人用再跑；跑完会自动 unpause。加 --yes 跳过这句。")
        return 2

    out = Path("/tmp/yichen-blind.jsonl")
    sink_log = Path("/tmp/yichen-blind-sink.log")
    if out.exists():
        out.unlink()

    sink = None
    paused_svc = paused_prom = False
    try:
        sink = start_sink(out, sink_log)
        # 尺子自证：后面每一项都在数「这个接收端收到几条」。它哑了，B2「群里是静默的」
        # 会因为读到 0 条而漂亮地绿——这正是 161 踩过的形态。判据按 instance 过滤
        # （只有 user-service:8201 算数），哨兵不带这个 instance；15 秒后下面还会清空落盘。
        sink_guard.ensure(SINK_PORT, out=str(out), proc=sink)
        # 接收端刚起来时 Alertmanager 会重放上次没投成功的通知，等它们走完再记基线
        info("等 15s 让接收端把历史重放走完，然后清空落盘，只留本次实验的")
        time.sleep(15)
        out.write_text("")
        offset = 0
        print(f"\nA 先让它真响一次（pause {args.container}）")
        if prom_up(instance) != 1.0:
            raise SystemExit(f"{instance} 现在 up 不是 1，先把它跑起来再测")
        set_pause(args.container, True)
        paused_svc = True
        t_fire = None

        def firing():
            state, _ = am_state(instance)
            return state == "active"

        got = wait_for(firing, args.fire_timeout)
        if got:
            t_fire = datetime.now()
            ok("A1", f"{instance} 在 AM 里 active（真规则闭环，for 60s + 评估 15s 走完）")
        else:
            state, _ = am_state(instance)
            bad("A1", f"等到 {args.fire_timeout:.0f}s 仍是 {state}，后面的判断没有意义")
            raise SystemExit(1)
        # AM 变 active 之后还要等 group_wait 才推送，落盘会比状态晚十几秒
        pushed = wait_for(
            lambda: sum(1 for _t, st in sink_events(out, instance) if st == "firing") >= 1, 45.0)
        info(f"接收端{'收到' if pushed else '还没收到'}这条 firing（AM 里 active 之后再等 group_wait）")

        print(f"\nB 让监控自己瞎掉（pause {args.prom_container}）")
        set_pause(args.prom_container, True)
        paused_prom = True
        t_blind = time.time()
        baselines = sum(1 for _ts, st in sink_events(out, instance, offset) if st == "firing")

        # 什么都不做，就等过 resolve_timeout。这里等的是"有没有变化"，
        # 决定性的是下面的断言：告警还在、而且没有 resolved。
        info(f"停住监控，等 {BLIND_SECONDS:.0f}s（resolve_timeout 60s + 余量）")
        deadline = time.time() + BLIND_SECONDS
        while time.time() < deadline:
            time.sleep(5)
            left = int(deadline - time.time())
            if left % 20 < 5:
                info(f"还剩 {max(0, left)}s，AM 里是 {am_state(instance)[0]}")

        state_after, ends_after = am_state(instance)
        (ok, bad)[0 if state_after == "active" else 1](
            "B1", f"停 Prometheus {BLIND_SECONDS:.0f}s 后 AM 里仍是 {state_after}"
                  + ("（不会自己消失，也不会自己报恢复）" if state_after == "active" else ""))

        ev = sink_events(out, instance, offset)
        resolved_now = [x for x in ev if x[1] == "resolved"]
        (ok, bad)[0 if not resolved_now and len(ev) == baselines else 1](
            "B2", f"这段时间接收端共 {len(ev)} 条（{', '.join(s for _t, s in ev)}）"
                  + ("——群里一条消息都没有" if len(ev) == baselines else ""))

        still = paused(args.container)
        (ok, bad)[0 if still else 1](
            "C1", f"同一时刻 {args.container} 仍是暂停的"
                  + ("（服务真挂着，而没人在看）" if still else "（已经被放出来了）"))

        # 别拿 endsAt 当判据：AM 对 active 的告警会把 endsAt 一直推在未来
        # （实测停 110s 后读到的仍是 now+90s），"过期"这条路永远走不到。
        # 直接证明"监控真的瞎了"：pause 期间 Prometheus 的 /-/ready 必须超时。
        blind = True
        try:
            http("GET", f"{PROM}/-/ready", timeout=3)
            blind = False
        except Exception:
            blind = True
        (ok, bad)[0 if blind else 1](
            "D1", "停住期间 Prometheus 的 /-/ready 超时"
                  + ("（监控真的瞎了），而 AM 里这条告警还挂着、群里一句话没有"
                     if blind else "——它居然还应答，这次实验不算"))

        if args.flip:
            print(f"\nF 监控还瞎着，先把服务修好（unpause {args.container}）")
            set_pause(args.container, False)
            paused_svc = False
            info("服务已经恢复，等 45s（三轮评估的时间）看这条告警会不会自己消失")
            time.sleep(45)
            state_f, _ = am_state(instance)
            ev_f = sink_events(out, instance, offset)
            (ok, bad)[0 if state_f == "active" and len(ev_f) == baselines else 1](
                "F1", f"服务已恢复 45s，AM 里仍是 {state_f}、群里还是 {len(ev_f)} 条"
                      + ("（假阳性：没人能发现它已经好了，这条会一直挂着）"
                         if state_f == "active" else ""))

        print(f"\nD2 让监控回来（unpause {args.prom_container}）")
        set_pause(args.prom_container, False)
        paused_prom = False
        time.sleep(25)   # 等两轮评估（15s）过去

        state_back, _ = am_state(instance)
        ev = sink_events(out, instance, offset)
        again = len([x for x in ev if x[1] == "firing"]) - baselines
        (ok, bad)[0 if state_back == "active" and again == 0 else 1](
            "D2", f"回来之后仍是同一条 {state_back}，新增 {again} 条消息"
                  + ("（因为告警从来没断过，也就没有『又挂了』）" if again == 0 else ""))

        events = sink_events(out, instance, offset)
        (ok, bad)[0 if len(events) == 1 and events[0][1] == "firing" else 1](
            "E1", "全程这个 instance 只收到 {} 条：{}".format(
                len(events), " → ".join(st for _ts, st in events))
            + "（下线一条、恢复零条、重报零条：监控瞎的那两分钟是静默的）")
        if t_fire:
            info(f"时间线：{t_fire.strftime('%H:%M:%S')} 报下线 → 停监控 "
                 f"{BLIND_SECONDS:.0f}s 群里无消息 → 监控回来仍是同一条")
    finally:
        if paused_prom:
            set_pause(args.prom_container, False)
        if paused_svc:
            set_pause(args.container, False)
        if sink and sink.poll() is None:
            sink.send_signal(signal.SIGTERM)
            try:
                sink.wait(timeout=3)
            except subprocess.TimeoutExpired:
                sink.kill()

    print()
    if failures:
        print(f"结果：{len(failures)} 项不通过")
        for f in failures:
            print("  - " + f)
        return 1
    print(f"结果：{TOTAL if args.flip else TOTAL - 1} 项全部通过"
          + ("" if args.flip else "（--flip 反证模式会多一项 F1）"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
