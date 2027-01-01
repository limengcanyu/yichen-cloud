#!/usr/bin/env python3
"""校验：接收端落盘文件到点会轮转，且轮转本身不丢记录。

为什么要有它：`/tmp/yichen-alerts.jsonl` 是"告警到底到没到"的唯一证据，
而接收端在本地可能连着跑几天。没有上限时它会把 `/tmp` 写满——写满之后先挂的是
接收端自己，Alertmanager 的重试还在继续，重试用完那条告警才真的没了。
所以轮转不是为了整洁，是为了让证据链不断。

六项：
  A 默认 8MB / 留 1 份；`--max-bytes 0` 明确关闭轮转
  B 到点轮转：写到上限就滚成 `.1`，当前文件不超过上限
  C 轮转不丢：所有分片行数之和等于发出去的条数，且每行都是完整 JSON
  D 份数受 `--keep` 限制：keep=1 时只有 `.1`，不会长出 `.2`
  E 轮转之后还能用：GET 还是那个 out，新记录接着写进当前文件
  F 并发 20 个 POST：一行不多一行不少，没有半行

用法：
    scripts/verify-alert-sink-rotate.py
    scripts/verify-alert-sink-rotate.py --keep-logs
"""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import sink_guard

ROOT = Path(__file__).resolve().parents[1]
SINK = ROOT / "scripts" / "alert-sink.py"
SINK_OVERRIDE = None
FAILS = []


def say(tag, ok, text):
    mark = "OK  " if ok else "FAIL"
    print(f"  [{mark}] {tag} {text}")
    if not ok:
        FAILS.append(f"{tag} {text}")


def payload(seq):
    return {
        "version": "4",
        "status": "firing",
        "alerts": [
            {
                "labels": {"alertname": "RotProbe", "application": "probe", "seq": str(seq)},
                "annotations": {"summary": f"第 {seq} 条探针"},
            }
        ],
    }


def post(port, seq, timeout=5):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/alert",
        data=json.dumps(payload(seq)).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status


def get(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
        return json.loads(resp.read())


def start(port, out, extra, logdir):
    cmd = [sys.executable, "-u", str(SINK_OVERRIDE or SINK), "--port", str(port), "--out", str(out)] + extra
    log = open(logdir / f"sink-{port}.log", "w", encoding="utf-8")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(40):
        if proc.poll() is not None:
            break
        try:
            info = get(port)
            if info.get("pid") == proc.pid:
                # 尺子自证：这个端口的 sink 得真能记下一条，后面数分片才有意义。
                # 哨兵会落进当前分片，`all_lines()` 会把它认出来剔掉（行数判据不许差一条）。
                sink_guard.ensure(port, out=str(out), proc=proc)
                return proc, info
        except (urllib.error.URLError, ConnectionError):
            pass
        time.sleep(0.1)
    proc.kill()
    raise RuntimeError(f"接收端没起来（:{port}），见 {logdir / f'sink-{port}.log'}")


def stop(proc):
    proc.send_signal(signal.SIGKILL)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def shards(out, keep):
    """返回 [(路径, 内容行), ...]，按"最老 → 最新"排。"""
    files = []
    for i in range(keep, 0, -1):
        p = Path(f"{out}.{i}")
        if p.exists():
            files.append(p)
    if Path(out).exists():
        files.append(Path(out))
    return [(p, p.read_text(encoding="utf-8").splitlines()) for p in files]


def all_lines(out, keep):
    return [line for _, lines in shards(out, keep) for line in lines
            if line.strip() and not sink_guard.is_guard_line(line)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep-logs", action="store_true", help="跑完不删临时目录")
    ap.add_argument("--sink", help="换一个 alert-sink.py 副本（反证用）")
    args = ap.parse_args()
    global SINK_OVERRIDE
    if args.sink:
        SINK_OVERRIDE = Path(args.sink)

    tmp = Path(tempfile.mkdtemp(prefix="sink-rotate-"))
    print(f"临时目录：{tmp}")

    # ---------- A 默认值 ----------
    print("\nA 默认值与关闭开关")
    out = tmp / "a.jsonl"
    proc, info = start(9330, out, [], tmp)
    say("A1", info.get("maxBytes") == 8_000_000, f"默认上限 {info.get('maxBytes')} 字节")
    say("A2", info.get("keep") == 1, f"默认保留 {info.get('keep')} 份历史")
    stop(proc)

    out0 = tmp / "a0.jsonl"
    proc, info = start(9331, out0, ["--max-bytes", "0"], tmp)
    for i in range(60):
        post(9331, i)
    stop(proc)
    total = len(all_lines(out0, 1))
    say("A3", total == 60 and not Path(f"{out0}.1").exists(),
        f"--max-bytes 0 时不轮转：{total} 行、无 .1 分片")

    # ---------- B 到点轮转 ----------
    print("\nB 到上限就滚一份")
    out = tmp / "b.jsonl"
    proc, _ = start(9332, out, ["--max-bytes", "2048", "--keep", "5"], tmp)
    for i in range(30):
        post(9332, i)
    stop(proc)
    sizes = [(p.name, p.stat().st_size) for p, _ in shards(out, 5)]
    has_shard = Path(f"{out}.1").exists()
    biggest = max(size for _, size in sizes) if sizes else 0
    say("B1", has_shard, f"出现了 .1 分片：{[n for n, _ in sizes]}")
    say("B2", biggest <= 2048, f"最大分片 {biggest} 字节（上限 2048）")

    # ---------- C 轮转不丢 ----------
    print("\nC 轮转不丢记录")
    lines = all_lines(out, 5)
    bad = 0
    for line in lines:
        try:
            json.loads(line)
        except json.JSONDecodeError:
            bad += 1
    say("C1", len(lines) == 30, f"分片合计 {len(lines)} 行（发出 30 条）")
    say("C2", bad == 0, f"半行/坏行 {bad} 条")

    # ---------- D 份数上限 ----------
    print("\nD 份数受 --keep 限制")
    out = tmp / "d.jsonl"
    proc, _ = start(9333, out, ["--max-bytes", "512", "--keep", "1"], tmp)
    for i in range(40):
        post(9333, i)
    stop(proc)
    extra = [p.name for p in tmp.glob("d.jsonl.*") if p.name not in ("d.jsonl.1",)]
    say("D1", Path(f"{out}.1").exists() and not extra,
        f"只有 .1：{[p.name for p in tmp.glob('d.jsonl.*')]}")

    # ---------- E 轮转之后还能用 ----------
    print("\nE 轮转之后还能接着收")
    out = tmp / "e.jsonl"
    proc, info = start(9334, out, ["--max-bytes", "512", "--keep", "2"], tmp)
    for i in range(8):
        post(9334, i)
    after = get(9334)
    for i in range(8, 12):
        post(9334, i)
    stop(proc)
    last_seq = []
    for line in shards(out, 2)[-1][1]:
        try:
            last_seq.append(json.loads(line)["payload"]["alerts"][0]["labels"]["seq"])
        except (json.JSONDecodeError, KeyError, IndexError):
            pass
    say("E1", after.get("out") == str(out) and after.get("pid") == info.get("pid"),
        f"GET 仍指同一个 out：{after.get('out')}")
    say("E2", "11" in last_seq, f"轮转后新记录进了当前文件：seq={last_seq}")

    # ---------- F 并发 ----------
    print("\nF 并发写不出半行")
    out = tmp / "f.jsonl"
    proc, _ = start(9335, out, ["--max-bytes", "4096", "--keep", "9"], tmp)
    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(lambda n: post(9335, n), range(20)))
    stop(proc)
    lines = all_lines(out, 9)
    bad = 0
    for line in lines:
        try:
            json.loads(line)
        except json.JSONDecodeError:
            bad += 1
    say("F1", len(lines) == 20 and bad == 0, f"20 条并发 → {len(lines)} 行，坏行 {bad}")

    print()
    if args.keep_logs:
        print(f"日志留在 {tmp}")
    else:
        shutil.rmtree(tmp, ignore_errors=True)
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
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    sys.exit(guarded(main)())
