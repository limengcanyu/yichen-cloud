#!/usr/bin/env python3
"""本地告警接收端：假装成群机器人，把 Alertmanager 推来的 webhook 落盘并打印摘要。

先验链路、后接真机器人：
  Alertmanager → 本脚本（HTTP 200）→ /tmp/yichen-alerts.jsonl
换成飞书/钉钉时，把 deploy/alertmanager/alertmanager.yml 的 receiver 换掉即可，
本脚本可以继续留着当"链路探针"。

用法：
    scripts/alert-sink.py                       # 监听 9099，写 /tmp/yichen-alerts.jsonl
    scripts/alert-sink.py --port 9099 --out /tmp/other.jsonl
"""
import argparse
import json
import os
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ARGS = None


# 适配器那边踩过的坑：ThreadingHTTPServer 下 print 的"正文 + 换行"是两次 write，
# 两页同时进来就会拼成 `[sink] resolved A[sink] resolved B`，按行看的人以为少了一条。
SAY_LOCK = threading.Lock()


def say(text):
    with SAY_LOCK:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()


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

        record = {"receivedAt": datetime.now().isoformat(timespec="seconds"), "payload": payload}
        with open(ARGS.out, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(record, ensure_ascii=False) + "\n")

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
        # Alertmanager 探活/人工 curl 用
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True, "out": ARGS.out, "pid": os.getpid()}).encode())

    def log_message(self, *args):  # 关掉默认的每请求一行日志，避免刷屏
        pass


def main():
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9099)
    parser.add_argument("--out", default="/tmp/yichen-alerts.jsonl")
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
    print(f"[sink] 监听 :{ARGS.port}，告警写入 {ARGS.out}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[sink] 退出", flush=True)
        return 0


if __name__ == "__main__":
    sys.exit(main())