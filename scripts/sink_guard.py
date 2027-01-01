#!/usr/bin/env python3
"""尺子自证：推一条带记号的探针，等它真的落到 jsonl 里，才允许脚本开始数条数。

第一百六十一轮踩到的：探索脚本用 `__file__` 往上推两级把仓库根算成了 `/`，
`alert-sink.py` 路径变成 `/scripts/alert-sink.py`，进程一秒就退、一个字没写；
而脚本读「jsonl 有几行」得到 0，于是三组「群里没声」的结论漂亮地成立——尺子哑了，
量出来的一切都是 0，而且不报错、不超时、不异常。

用法（就一行，放在起完 sink 之后）：

    import sink_guard
    ...
    sink_guard.ensure(ARGS.sink_port, ARGS.out)

它做三件事：
  1. 问一次 `GET /`，拿到这个端口上的 sink 自报的 pid 与 out（这两个数用来对账，
     但**不作为已记账的证据**——自报的数可以撒谎，161 的 B2 就是照着这个造的）；
  2. 推一条 `alertname=YichenSinkGuard / instance=sink-guard:<记号>` 的探针；
  3. 等 jsonl 里真的出现这个记号；等不到就抛错，把「端口在不在、行数多少、sink 日志」
     一起打出来。

记号带进程号与自增序号，且 alertname 是独立的 `YichenSinkGuard`——各脚本的
`sink_hits(tag)` 都按自己的记号过滤，这条哨兵不会污染它们「群里几条」的计数。
"""

import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

_SEQ = [0]
MARK = "sink-guard"
ALERTNAME = "YichenSinkGuard"


def _busy(port):
    with socket.socket() as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def health(port):
    try:
        with urllib.request.urlopen("http://127.0.0.1:{}/".format(port), timeout=3) as resp:
            return json.loads(resp.read().decode() or "{}")
    except Exception:  # noqa: BLE001
        return None


def _push(port, tag):
    payload = {
        "receiver": "local-sink",
        "status": "firing",
        "alerts": [{
            "status": "firing",
            "labels": {"alertname": ALERTNAME, "application": "yichen-observability",
                       "instance": tag, "severity": "warning"},
            "annotations": {"summary": "尺子自证：这条不落盘，后面的条数就别信"},
            "startsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "endsAt": "0001-01-01T00:00:00Z",
        }],
        "groupLabels": {"alertname": "YichenSinkGuard"},
        "commonLabels": {},
        "commonAnnotations": {},
        "version": "4",
    }
    req = urllib.request.Request("http://127.0.0.1:{}/alert".format(port),
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:  # noqa: BLE001
        return 0


def _lines(out):
    try:
        with open(out, encoding="utf-8") as fp:
            return sum(1 for line in fp if line.strip())
    except OSError:
        return -1


def is_guard(payload):
    """这一条 webhook 载荷是不是哨兵（按 alertname 认，不按 instance）。"""
    for alert in (payload or {}).get("alerts") or []:
        if ((alert.get("labels") or {}).get("alertname")) == ALERTNAME:
            return True
    return False


def strip_guard(records):
    """把哨兵行从「接收端记下的所有行」里剔掉。

    按记号过滤的判据（`instance == 本轮记号`）本来就不会匹配哨兵；但有的脚本直接读
    「落盘了几行 / 几页」，哨兵会实实在在地多出一条——那类脚本必须过这一道，
    否则「页数对不对」永远差一条，而且看不出差在哪。
    """
    keep = []
    for record in records or []:
        if is_guard((record or {}).get("payload") or {}):
            continue
        keep.append(record)
    return keep


def is_guard_line(line):
    """一行 jsonl（原始字符串）是不是哨兵。

    `strip_guard()` 吃的是解析过的载荷列表，适合「读出来再判」的脚本；可有的脚本
    直接把文件读成行、按**行数**做判据（接收端轮转就是：分片行数之和必须等于发出去
    的条数）。那类判据里哨兵就是实实在在一行，只能按行认。解不开的行一律当普通行——
    坏行自有别的判据管，这里不越权。
    """
    try:
        record = json.loads(line)
    except (TypeError, ValueError):
        return False
    if not isinstance(record, dict):
        return False
    return is_guard(record.get("payload") or record)


def ensure(port, out=None, timeout=5.0, log_hint="", proc=None):
    """推一条哨兵并等它落盘；失败抛 SystemExit（脚本整体判红，而不是带着假数继续跑）。

    `proc` 是调用方刚起的那个 sink。**失败时先把它收掉**再抛：不传的话，尺子一响
    就把一个占着端口的孤儿留在地上，后面每一步都要先手工清端口（第一百六十五轮实测：
    连跑五个脚本、五次强制失败，留下了五个孤儿）。
    """

    def _fail(message):
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                proc.kill()
        raise SystemExit(message)

    if os.environ.get("SINK_GUARD_FORCE_FAIL"):
        # 反证开关：尺子照常该响的时候，脚本到底会不会红？
        # 把它接在脚本里只是"加了控制"，控制**响**的那一路没人验过——这个开关就是验它。
        _fail("尺子自证失败：SINK_GUARD_FORCE_FAIL=1 强制失败（反证用，不是真故障）")
    _SEQ[0] += 1
    tag = "{}-{}-{}".format(MARK, os.getpid(), _SEQ[0])
    snap = health(port) if _busy(port) else None
    if snap is None:
        _fail("尺子自证失败：{} 上问不到 sink（端口没起？看 {}）".format(port, log_hint or "sink 日志"))
    target = out or snap.get("out") or ""
    status = _push(port, tag)
    if status != 200:
        _fail("尺子自证失败：哨兵被拒（HTTP {}，端口 {}，out {}）".format(status, port, target))
    deadline = time.time() + timeout
    while time.time() < deadline:
        if target:
            try:
                with open(target, encoding="utf-8") as fp:
                    for line in fp:
                        if tag in line:
                            return True
            except OSError:
                pass
        time.sleep(0.1)
    _fail(
        "尺子自证失败：推了一条（端口 {} 回 200），但 {} 里没有它（现有 {} 行）——"
        "这种时候「群里 0 条」什么都没证明，先查 {} 是不是没起来".format(
            port, target or "out 不明", _lines(target) if target else -1,
            log_hint or "sink 日志"))


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="尺子自证：推一条哨兵，等它落盘")
    ap.add_argument("--port", type=int, default=9099)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    if ensure(args.port, args.out):
        print("[PASS] {} 真的记到了账".format(args.port))
