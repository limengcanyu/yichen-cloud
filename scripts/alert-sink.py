#!/usr/bin/env python3
"""本地告警接收端：假装成群机器人，把 Alertmanager 推来的 webhook 落盘并打印摘要。

先验链路、后接真机器人：
  Alertmanager → 本脚本（HTTP 200）→ /tmp/yichen-alerts.jsonl
换成飞书/钉钉时，把 deploy/alertmanager/alertmanager.yml 的 receiver 换掉即可，
本脚本可以继续留着当"链路探针"。

落盘是要轮转的：这个进程在本地可能连着跑几天，`/tmp` 写满之后它自己先挂——
挂掉的那一刻 Alertmanager 的重试还在继续，重试用完告警才真的没了。所以
`--max-bytes` 到点就把当前文件改名成 `<out>.1` 再开新的一篇，`--keep` 决定留几份历史。

150：这个账本原来不在任何人的账上（Prometheus 不抓它、没有规则看它、136 的
up 覆盖审计也只数 5 个 job）。它挂了群里照样有消息，所以没人会发现。现在它暴露
`/metrics`（收到几次 / 记下几条 / 写盘失败几次 / 文件多大），规则用"有请求但没记录"
判断"它还在不在真记账"——只看进程在不在是不够的：`/tmp` 被清、磁盘满、权限变，
进程都还在、端口都通。

用法：
    scripts/alert-sink.py                       # 监听 9099，写 /tmp/yichen-alerts.jsonl
    scripts/alert-sink.py --port 9099 --out /tmp/other.jsonl
    scripts/alert-sink.py --max-bytes 2048 --keep 2   # 验轮转用：每 2KB 滚一份，留两份
"""
import argparse
import json
import os
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ARGS = None

# 写盘 + 轮转必须是原子的：两个 POST 同时进来，一个在 rename、一个在 open，
# 轻则丢一行，重则两行拼在一起——而这个文件正是"告警到底到没到"的唯一证据。
WRITE_LOCK = threading.Lock()

# 150：这个进程原来是"没人看的账本"。它挂了群里照样有消息，所以没人会发现；
# 更隐蔽的是它在、端口通、却写不进盘（/tmp 被清、磁盘满、目录权限变），
# 而 main() 只在启动时试写一次。三个计数就是为了把这两种情况分开：
#   requests 收到过 POST、records 成功落过行 —— 有请求没记录 = 写着写不进去了。
# 不能只看"最后一条记录太旧"：没有告警的夜里账本本来就该是空的，那样会天天误报。
COUNT = {"requests": 0, "records": 0, "writeErrors": 0}
COUNT_LOCK = threading.Lock()


# 适配器那边踩过的坑：ThreadingHTTPServer 下 print 的"正文 + 换行"是两次 write，
# 两页同时进来就会拼成 `[sink] resolved A[sink] resolved B`，按行看的人以为少了一条。
SAY_LOCK = threading.Lock()


def say(text):
    with SAY_LOCK:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()


def rotate(out, keep):
    """把当前文件滚成 <out>.1，旧的依次后移，超过 keep 份的最老一份直接删。

    keep=0 表示不要历史：直接清空当前文件（轮转的意义只剩"控制体积"）。
    """
    if keep <= 0:
        open(out, "w", encoding="utf-8").close()
        return
    for i in range(keep, 1, -1):
        older, newer = f"{out}.{i}", f"{out}.{i - 1}"
        if os.path.exists(newer):
            os.replace(newer, older)
    if os.path.exists(out):
        os.replace(out, f"{out}.1")
    oldest = f"{out}.{keep}"
    if os.path.exists(f"{out}.{keep + 1}"):
        os.remove(f"{out}.{keep + 1}")


def append_record(line):
    """追加一行；写之前先看会不会超限，超了就轮转。

    判据用"现有大小 + 这一行"，而不是"写完再判断"——后者会把某一篇写到
    max_bytes 之上一整条记录的长度，而那条记录恰好可能是最长的那页告警。

    150：写不进去要**抛出去**，不能吞。吞掉的话调用方照样回 200，AM 认为投递成功、
    连重试都不做，账本缺口连痕迹都没有。
    """
    with WRITE_LOCK:
        limit = ARGS.max_bytes
        if limit > 0 and os.path.exists(ARGS.out):
            size = os.path.getsize(ARGS.out)
            if size > 0 and size + len(line.encode("utf-8")) > limit:
                rotate(ARGS.out, ARGS.keep)
        with open(ARGS.out, "a", encoding="utf-8") as fp:
            fp.write(line)
            fp.flush()


def count(key, n=1):
    with COUNT_LOCK:
        COUNT[key] += n


def snapshot():
    with COUNT_LOCK:
        snap = dict(COUNT)
    try:
        snap["fileBytes"] = os.path.getsize(ARGS.out) if os.path.exists(ARGS.out) else 0
    except OSError:
        snap["fileBytes"] = -1
    return snap


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if not self.path.startswith("/alert"):
            self.send_error(404, "only /alert")
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            say(f"[sink] 收到非法 JSON：{exc}")
            self.send_error(400, "invalid json")
            return

        count("requests")
        record = {"receivedAt": datetime.now().isoformat(timespec="seconds"), "payload": payload}
        try:
            append_record(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            count("writeErrors")
            say(f"[sink] 写盘失败（{type(exc).__name__}: {exc}）——回 500，让 AM 重试")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":false,"error":"write failed"}')
            return
        count("records", len(payload.get("alerts") or []) or 1)

        # 打印人眼可读的一行摘要，方便边跑边看
        for alert in payload.get("alerts", []):
            labels = alert.get("labels", {})
            say(
                f"[sink] {alert.get('status', '?'):8s} "
                f"{labels.get('alertname', '?')} "
                f"{labels.get('instance') or labels.get('application', '')}",
            )
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def do_GET(self):
        snap = snapshot()
        if self.path.startswith("/metrics"):
            # 150：Prometheus 抓这里。四个数各自的用途见文件头 COUNT 那段注释。
            body = (
                "# HELP yichen_alert_sink_requests_total 收到的告警推送次数\n"
                "# TYPE yichen_alert_sink_requests_total counter\n"
                f"yichen_alert_sink_requests_total {snap['requests']}\n"
                "# HELP yichen_alert_sink_records_total 成功落盘的告警条数\n"
                "# TYPE yichen_alert_sink_records_total counter\n"
                f"yichen_alert_sink_records_total {snap['records']}\n"
                "# HELP yichen_alert_sink_write_errors_total 写盘失败次数\n"
                "# TYPE yichen_alert_sink_write_errors_total counter\n"
                f"yichen_alert_sink_write_errors_total {snap['writeErrors']}\n"
                "# HELP yichen_alert_sink_file_bytes 当前账本文件大小\n"
                "# TYPE yichen_alert_sink_file_bytes gauge\n"
                f"yichen_alert_sink_file_bytes {snap['fileBytes']}\n"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())
            return
        # Alertmanager 探活/人工 curl 用
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({
            "ok": True,
            "out": ARGS.out,
            "pid": os.getpid(),
            "maxBytes": ARGS.max_bytes,
            "keep": ARGS.keep,
            "requests": snap["requests"],
            "records": snap["records"],
            "writeErrors": snap["writeErrors"],
            "fileBytes": snap["fileBytes"],
        }).encode())

    def log_message(self, *args):  # 关掉默认的每请求一行日志，避免刷屏
        pass


def main():
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9099)
    parser.add_argument("--out", default="/tmp/yichen-alerts.jsonl")
    parser.add_argument("--max-bytes", type=int, default=8_000_000,
                        help="单个文件上限，到点轮转成 <out>.1；0 表示不轮转")
    parser.add_argument("--keep", type=int, default=1,
                        help="保留几份历史（<out>.1 … <out>.N）；0 表示不保留，直接清空")
    ARGS = parser.parse_args()

    # 落盘路径先试一次再开监听。否则路径写不进去时它照样回 200，
    # 调用方（verify-alert-rules.sh）要到几十秒后才发现"没收到"，
    # 而那时的报错会指向 Alertmanager 的 receiver 配置——查错方向从一开始就是歪的。
    try:
        with open(ARGS.out, "a", encoding="utf-8"):
            pass
    except OSError as exc:
        say(f"[sink] 无法写入 {ARGS.out}：{exc}")
        return 2

    server = ThreadingHTTPServer(("0.0.0.0", ARGS.port), Handler)
    limit = f"{ARGS.max_bytes} 字节" if ARGS.max_bytes > 0 else "不限"
    print(f"[sink] 监听 :{ARGS.port}，告警写入 {ARGS.out}"
          f"（单文件上限 {limit}，留 {ARGS.keep} 份历史）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[sink] 退出", flush=True)
        return 0


if __name__ == "__main__":
    sys.exit(main())