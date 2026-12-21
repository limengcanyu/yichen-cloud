#!/usr/bin/env python3
"""验适配器对 Alertmanager 的响应语义：配了几个渠道就发几个、渠道拒收算不算失败。

Alertmanager 只认 HTTP 状态：2xx 就当投出去了，不再重试。于是适配器有两个坑：

1. 配了 feishu+dingtalk 时只发第一个（每个分支都 return），钉钉一条也收不到，
   启动日志却照样打印"渠道 feishu, dingtalk"；
2. 群机器人回 200 但业务码非 0（飞书 code=19021 签名错、钉钉 errcode=130101 限流）
   时回 200，AM 记成功、不重试——告警静默蒸发。

本脚本用两个假机器人（可任意指定 HTTP 码与响应体）逐项确认这两条，并确认
"宁可重复不丢"：部分失败时回 502，错误摘要里点名哪个渠道已经成功过了。
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("FORWARD_DELIVERY_PORT", "9110"))
FS_PORT = int(os.environ.get("FS_BOT_PORT", "9210"))
DT_PORT = int(os.environ.get("DT_BOT_PORT", "9211"))

HERE = os.path.dirname(os.path.abspath(__file__))
FORWARD = os.path.join(HERE, "alert-forward.py")

ALERT = {
    "status": "firing",
    "labels": {
        "alertname": "ForwardDeliveryProbe",
        "severity": "critical",
        "application": "yichen-order-service",
        "instance": "order-service:8204",
    },
    "annotations": {"summary": "order-service:8204 已下线"},
    "startsAt": "2026-12-21T07:06:23Z",
    "endsAt": "0001-01-01T00:00:00Z",
}
PAYLOAD = {
    "receiver": "probe",
    "status": "firing",
    "alerts": [ALERT],
    "groupLabels": {"alertname": "ForwardDeliveryProbe"},
    "commonLabels": {},
    "commonAnnotations": {},
    "version": "4",
}

PASSED = []
FAILED = []


def ok(name, detail=""):
    PASSED.append(name)
    print(f"  [PASS] {name}" + (f" —— {detail}" if detail else ""))


def bad(name, detail=""):
    FAILED.append(name)
    print(f"  [FAIL] {name}" + (f" —— {detail}" if detail else ""))


def check(name, cond, detail=""):
    ok(name, detail) if cond else bad(name, detail)
    return cond


def port_free(port):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


class Bot:
    """假群机器人：固定 HTTP 码 + 固定响应体，把收到的请求记在 hits 里。"""

    def __init__(self, port, code=200, body='{"code":0}'):
        self.port = port
        self.code = code
        self.body = body
        self.hits = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = {"_raw": raw.decode(errors="replace")}
                outer.hits.append({"path": self.path, "body": data})
                payload = outer.body.encode()
                self.send_response(outer.code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def hit_count(self):
        return len(self.hits)

    def reset(self):
        self.hits.clear()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def start_forward(*args):
    log = open(f"/tmp/yichen-forward-delivery-{PORT}.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, FORWARD, "--port", str(PORT)] + list(args),
        stdout=log, stderr=subprocess.STDOUT,
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/healthz", timeout=1) as resp:
                resp.read()
            return proc, log
        except Exception:
            time.sleep(0.2)
    proc.kill()
    raise RuntimeError("适配器没起来，看 /tmp/yichen-forward-delivery-{}.log".format(PORT))


def stop_forward(proc, log):
    try:
        proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass
    try:
        log.close()
    except Exception:
        pass
    deadline = time.time() + 5
    while time.time() < deadline and not port_free(PORT):
        time.sleep(0.2)


def push():
    """推一页，返回 (HTTP 码, 响应体 dict)。502 要当数据读，不能当异常抛出。"""
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/alert",
        data=json.dumps(PAYLOAD).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw or b"{}")
        except ValueError:
            return exc.code, {"_raw": raw.decode(errors="replace")}


def run_case(fs_code, fs_body, dt_code, dt_body, extra=()):
    """起一对假机器人 + 一个适配器，推一页，收工后全拆掉。"""
    fs = Bot(FS_PORT, fs_code, fs_body)
    dt = Bot(DT_PORT, dt_code, dt_body)
    proc, log = start_forward("--feishu", f"http://127.0.0.1:{FS_PORT}/hook",
                              "--dingtalk", f"http://127.0.0.1:{DT_PORT}/hook", *extra)
    try:
        status, body = push()
        time.sleep(0.3)
        return status, body, fs, dt
    finally:
        stop_forward(proc, log)


def main():
    print("适配器对 Alertmanager 的响应语义（双渠道 / 业务码 / 部分失败）")
    for port in (PORT, FS_PORT, DT_PORT):
        if not port_free(port):
            print(f"端口 {port} 被占用，先停掉占用者再跑")
            return 1

    # A / B 两个渠道都发，且发的是同一页的不同形态
    status, body, fs, dt = run_case(200, '{"code":0}', 200, '{"errcode":0}')
    try:
        check("A 配两个渠道就发两个", status == 200 and fs.hit_count() == 1 and dt.hit_count() == 1
              and "feishu" in str(body.get("delivered")) and "dingtalk" in str(body.get("delivered")),
              f"回 {status}，飞书 {fs.hit_count()} 条、钉钉 {dt.hit_count()} 条，delivered={body.get('delivered')}")

        fs_body = fs.hits[0]["body"] if fs.hits else {}
        dt_body = dt.hits[0]["body"] if dt.hits else {}
        fs_text = json.dumps(fs_body, ensure_ascii=False)
        dt_text = json.dumps(dt_body, ensure_ascii=False)
        check("B 两个渠道发的是同一页",
              fs_body.get("msg_type") == "text" and dt_body.get("msgtype") == "markdown"
              and "ForwardDeliveryProbe" in fs_text and "ForwardDeliveryProbe" in dt_text
              and "order-service:8204" in fs_text and "order-service:8204" in dt_text,
              "飞书 text 含告警名与服务名，钉钉 markdown 同")
    finally:
        fs.close()
        dt.close()

    # C 飞书 200 但签名错
    status, body, fs, dt = run_case(200, '{"code":19021,"msg":"sign match fail"}', 200, '{"errcode":0}')
    try:
        check("C 飞书 200 但 code=19021 回 502", status == 502 and "19021" in json.dumps(body, ensure_ascii=False),
              f"回 {status}，{str(body.get('error'))[:80]}")
    finally:
        fs.close()
        dt.close()

    # D 钉钉 200 但被限流
    status, body, fs, dt = run_case(200, '{"code":0}', 200, '{"errcode":130101,"errmsg":"send too fast"}')
    try:
        check("D 钉钉 200 但 errcode=130101 回 502", status == 502 and "130101" in json.dumps(body, ensure_ascii=False),
              f"回 {status}，{str(body.get('error'))[:80]}")
    finally:
        fs.close()
        dt.close()

    # E HTTP 层 500 依然是失败
    status, body, fs, dt = run_case(500, "boom", 200, '{"errcode":0}')
    try:
        check("E 飞书 HTTP 500 回 502", status == 502, f"回 {status}")
    finally:
        fs.close()
        dt.close()

    # F 部分失败：飞书成了、钉钉没成，回 502 且点名谁成了（AM 会重试，飞书会重复收到）
    status, body, fs, dt = run_case(200, '{"code":0}', 500, "boom")
    try:
        err = str(body.get("error"))
        check("F 部分失败回 502 并点名已成功的渠道",
              status == 502 and "dingtalk" in err and "feishu" in err and fs.hit_count() == 1,
              f"回 {status}，飞书先收到 {fs.hit_count()} 条，错误：{err[:70]}")
    finally:
        fs.close()
        dt.close()

    # G 老机器人回纯文本 ok：2xx + 非 JSON 不能判成失败
    status, body, fs, dt = run_case(200, "ok", 200, '{"errcode":0}')
    try:
        check("G 回纯文本 ok 算成功", status == 200, f"回 {status}")
    finally:
        fs.close()
        dt.close()

    # H dry-run 两个渠道都不真发
    status, body, fs, dt = run_case(200, '{"code":0}', 200, '{"errcode":0}', extra=("--dry-run",))
    try:
        check("H dry-run 两个渠道都不发",
              status == 200 and fs.hit_count() == 0 and dt.hit_count() == 0
              and "dingtalk" in str(body.get("delivered")),
              f"回 {status}，两侧各 {fs.hit_count()}/{dt.hit_count()} 条，delivered={body.get('delivered')}")
    finally:
        fs.close()
        dt.close()

    # I 纯函数负向：业务码判定不能退化成"只要 2xx 就成功"
    sys.path.insert(0, HERE)
    import importlib

    forward = importlib.import_module("alert-forward")
    bad_cases = [
        ("feishu", '{"code":19021,"msg":"sign match fail"}'),
        ("dingtalk", '{"errcode":130101}'),
        ("feishu", '{"StatusCode":19002}'),
    ]
    good_cases = [
        ("feishu", '{"code":0,"msg":"success"}'),
        ("feishu", '{"StatusCode":0}'),
        ("dingtalk", '{"errcode":0}'),
        ("feishu", "ok"),
    ]
    wrong = [f"{ch}:{body}" for ch, body in bad_cases if forward.channel_ok(ch, body)]
    wrong += [f"{ch}:{body}" for ch, body in good_cases if not forward.channel_ok(ch, body)]
    check("I 业务码判定（拒收判失败、回 ok 判成功）", not wrong,
          "全部正确" if not wrong else "判错：" + "；".join(wrong))

    print(f"\n{len(PASSED)}/{len(PASSED) + len(FAILED)} 通过")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback

        traceback.print_exc()
        sys.exit(2)
