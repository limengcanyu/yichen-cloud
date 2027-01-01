#!/usr/bin/env python3
"""把 alertmanager.yml 改坏之后，告警通道还在不在。

告警系统最常见的自伤不是"规则写错"，而是**改配置把通道改哑**：手改 YAML 缩进错一格，
`POST /-/reload` 打完就走，以为生效了。真相是 Alertmanager 拒了这次 reload、继续用旧配置
跑——这本身是好事；但没人看 reload 的响应体，第二天你会发现"配置改了却没有效果"。

这个脚本拿真 Alertmanager（0.28.1）验四件事：

A 基线：记下生效配置（`/api/v2/status` 的 `config.original`，解析后的规范形式）与文件字节；
B 把文件原地写坏（`resolve_timeout: [1m`），`/-/reload` 必须**非 2xx**，响应体要写明原因；
C 坏配置下 `config.original` 必须与基线**逐字相同**——旧配置仍在跑，没被半截配置替换；
D 坏配置下 Alertmanager 仍能收告警：塞一条探针，接收端（:9099）能落盘；
E 文件还原后 reload 回到 200，`config.original` 仍等于基线；
F 最后字节级核对：文件 sha1 与备份一致，别把实验留下的坏配置带进下一个步骤。

用法：
    python3 scripts/verify-alertmanager-config-guard.py

需要：Alertmanager 9093（配置是单文件挂载时原地写才生效，换 inode 会让挂载失效）、
接收端 9099 空闲。
"""

import argparse
import hashlib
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
from datetime import datetime, timedelta, timezone

import sink_guard

DEFAULT_AM = os.environ.get("AM", "http://127.0.0.1:9093")
DEFAULT_YML = os.environ.get(
    "AM_YML", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "deploy", "alertmanager", "alertmanager.yml"))
SINK_PORT = int(os.environ.get("SINK_PORT", "9099"))
DISPATCH_TIMEOUT = int(os.environ.get("DISPATCH_TIMEOUT", "40"))

ARGS = None
results = []
own_sink = []
work = None


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def info(text):
    print("[INFO] {}".format(text))


def http(method, url, body=None, timeout=20):
    """返回 (状态码, 正文)。4xx/5xx 不抛异常——reload 失败正是要看的正常结果。"""
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def reload_config():
    return http("POST", ARGS.am + "/-/reload")


def effective_config():
    code, body = http("GET", ARGS.am + "/api/v2/status")
    if code != 200:
        raise RuntimeError("读不到 /api/v2/status：{}".format(code))
    return json.loads(body)["config"]["original"]


def sha1_text(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]


def sha1_file(path):
    with open(path, "rb") as fp:
        return hashlib.sha1(fp.read()).hexdigest()[:8]


def write_in_place(path, text):
    """原地改字节：打开同一个 inode 覆盖写。

    `mv`/`sed -i` 会换 inode，而 `alertmanager.yml` 是 `:ro` 单文件挂载——换了 inode 之后
    容器里还是旧文件，脚本会验出一个"reload 没生效"的假象（第一百一十一轮踩过）。
    """
    with open(path, "w", encoding="utf-8") as fp:
        fp.write(text)


def sink_reply():
    try:
        with urllib.request.urlopen("http://127.0.0.1:{}/".format(SINK_PORT), timeout=2) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001  拒连/超时都算"没有"
        return None


def start_sink():
    reply = sink_reply()
    if reply and reply.get("pid"):
        try:
            os.kill(int(reply["pid"]), 9)
        except OSError:
            pass
        time.sleep(1)
    out = os.path.join(work, "alerts.jsonl")
    open(out, "w", encoding="utf-8").close()
    proc = subprocess.Popen(
        [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "alert-sink.py"),
         "--port", str(SINK_PORT), "--out", out],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(20):
        reply = sink_reply()
        if reply and reply.get("pid") == proc.pid:
            own_sink.append(proc.pid)
            # 尺子自证：端口归自己了，还得真能记下一条——后面「坏配置下仍能收告警」
            # 是按 alertname 找这一条（saw_alert），哨兵的名字不同，不会混进去。
            sink_guard.ensure(SINK_PORT, out=out, proc=proc)
            return out
        if proc.poll() is not None:
            return None
        time.sleep(0.5)
    return None


def saw_alert(out, alertname, timeout=DISPATCH_TIMEOUT):
    """等接收端落盘里出现这条探针。读的时候要容忍半行（sink 还在写）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with open(out, encoding="utf-8") as fp:
                for line in fp:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    for alert in record.get("payload", {}).get("alerts", []):
                        if alert.get("labels", {}).get("alertname") == alertname:
                            return record.get("receivedAt")
        except FileNotFoundError:
            pass
        time.sleep(2)
    return None


def poison(text):
    """把配置写坏：优先动 `resolve_timeout`，配置结构变了就退化成尾部追加。"""
    broken = text.replace("resolve_timeout: 1m\n", "resolve_timeout: [1m\n", 1)
    if broken == text:
        broken = text + "\nbroken_yaml: [\n"
    return broken


def main():
    if ARGS is None:
        raise RuntimeError("ARGS 未初始化")
    yml = ARGS.yml
    if not os.path.exists(yml):
        bad("A 基线", "找不到 {}".format(yml))
        return finish()

    original_bytes = open(yml, "rb").read()
    original_text = original_bytes.decode("utf-8")
    backup = os.path.join(work, "alertmanager.yml.bak")
    shutil.copyfile(yml, backup)

    baseline = effective_config()
    ok("A 基线", "文件 {} 字节（sha {}），生效配置 {} 字符（sha {}）".format(
        len(original_bytes), sha1_file(yml), len(baseline), sha1_text(baseline)))

    restored = False
    try:
        write_in_place(yml, poison(original_text))
        code, body = reload_config()
        if code >= 400 and "failed to reload config" in body:
            ok("B 坏配置被拒", "reload 回 {}：{}".format(code, body.strip().splitlines()[0][:90]))
        else:
            bad("B 坏配置被拒", "reload 回 {}，正文 {}".format(code, body.strip()[:90]))

        now = effective_config()
        if now == baseline:
            ok("C 旧配置还在跑", "config.original 与基线逐字相同（sha {}）".format(sha1_text(now)))
        else:
            bad("C 旧配置还在跑", "config.original 变了：{0} 字符 → {1} 字符".format(
                len(baseline), len(now)))

        out = start_sink()
        if not out:
            bad("D 坏配置下仍能收告警", "接收端 {} 起不来".format(SINK_PORT))
        else:
            name = "YichenConfigGuardProbe"
            starts = datetime.now(timezone.utc)
            # AM 的 /api/v2/alerts 收的是**数组**，不是 {"alerts": [...]}：
            # 后者回 400 `cannot unmarshal object into Go value of type models.PostableAlerts`。
            payload = [{
                # `run` 带 pid：AM 对同组同标签的告警在 repeat_interval（1h）内只通知一次，
                # 标签固定的话，同一个 AM 上连跑两遍第二遍必定收不到（本地实测：4/6）。
                "labels": {"alertname": name, "severity": "warning",
                           "application": "yichen-order-service", "run": str(os.getpid())},
                "annotations": {"summary": "坏配置探针"},
                "startsAt": starts.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "endsAt": (starts + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            }]
            code, body = http("POST", ARGS.am + "/api/v2/alerts", payload)
            got = saw_alert(out, name) if code < 300 else None
            if got:
                ok("D 坏配置下仍能收告警", "POST 回 {}，{} 秒后落到接收端".format(
                    code, int(time.time() - starts.timestamp())))
            else:
                bad("D 坏配置下仍能收告警", "POST 回 {}，{} 秒内接收端没收到".format(
                    code, DISPATCH_TIMEOUT))
    finally:
        write_in_place(yml, original_text)
        code, _ = reload_config()
        restored = code < 300
        for pid in own_sink:
            try:
                os.kill(pid, 9)
            except OSError:
                pass

    if restored:
        ok("E 还原后 reload 回 200", "config.original 仍是那条（sha {}）".format(
            sha1_text(effective_config())))
    else:
        bad("E 还原后 reload 回 200", "还原后 reload 仍然失败")

    same = sha1_file(yml) == sha1_file(backup) and open(yml, "rb").read() == original_bytes
    if same:
        ok("F 文件字节已还原", "sha {} 与备份一致".format(sha1_file(yml)))
    else:
        bad("F 文件字节已还原", "文件与备份不一致，配置可能停在坏状态")

    return finish()


def finish():
    for pid in own_sink:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    if work and os.path.isdir(work):
        shutil.rmtree(work, ignore_errors=True)
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    if failed:
        for _, name, detail in failed:
            print("  失败: {} — {}".format(name, detail))
        return 1
    return 0


def guarded():
    """任何未预期异常都打 traceback，但仍然给出结果行。

    另外把 SIGTERM 变成异常：CI 的 `timeout-minutes` 到期会发 TERM，默认行为是进程当场死、
    `finally` 不执行——这一步的 finally 负责把改坏的 alertmanager.yml 写回去，留在坏状态
    会把后面所有步骤一起带下水。
    """
    global ARGS, work

    def _term(signum, frame):
        raise RuntimeError("收到 SIGTERM，先还原配置再退出")

    signal.signal(signal.SIGTERM, _term)
    parser = argparse.ArgumentParser()
    parser.add_argument("--am", default=DEFAULT_AM)
    parser.add_argument("--yml", default=DEFAULT_YML, help="alertmanager.yml 的真实路径")
    ARGS = parser.parse_args()
    work = tempfile.mkdtemp(prefix="yichen-config-guard-")
    try:
        return main()
    except Exception as exc:  # noqa: BLE001  兜底就是它的职责
        import traceback
        traceback.print_exc()
        bad("Z 脚本未预期异常", "{}: {}".format(type(exc).__name__, exc))
        return finish()


if __name__ == "__main__":
    sys.exit(guarded())
