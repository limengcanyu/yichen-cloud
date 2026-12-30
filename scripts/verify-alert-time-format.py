#!/usr/bin/env python3
"""群文案里的「开始于」，是几点？（第一百一十七轮）

第一百一十二轮验过文案的**头行**和**持续**，没验过那个被直接抄下来的时间。
实测发现它是 Alertmanager 给的 UTC 原串，截前 19 个字符：

    开始于：2026-12-21T07:06:23

而同一页的日志行写的是本地时间 `[forward] 17:21:23`。也就是说一页消息里两个时钟，
差的正好是 8 小时。值班的人按"开始于"往回推影响面，会整体错 8 小时。

本轮把这一行改成换算过、且写明时区的时间：

    开始于：2026-12-21 15:06:23（北京时间）

判定（任一不满足即失败）：

    A 前置：适配器起来了，且 9100 上应答的就是这次起的进程
    B firing 页：「开始于」不再是裸 RFC3339（不含 T、不以 Z 结尾）
    C firing 页：时刻是 07:06:23Z + 8 小时 = 15:06:23（同一天）
    D firing 页：写明时区（北京时间 / UTC+8）
    E resolved 页：时间同样正确，且「持续」仍是 90 秒（换时区不许动差值）
    F 进程时区换成 UTC 再起一次，输出仍是 15:06:23——不能跟着进程时区漂，
      否则本机（CST）绿、CI（UTC）绿出来的是另一种字
    G 负向：把旧格式那种行（裸 `2026-12-21T07:06:23`）喂给判据，必须判红
    H 噪声：日志里同时有别人的恢复页（真实时间、别的持续）与我方页时，只许挑我方那条
      （H1 纯函数混排挑块；H2 真往里写一段别人的页，E 仍要绿）

第一百六十轮的来历：CI run 52683180335 里 E 变红，读到的却是"开始于：2026-12-30 13:19:02"
——那是 AM 里一条**真实**告警的恢复页，被投递进了本脚本刚起的 dry-run 适配器
（本脚本探针原来直接借用 `YichenServiceDown / yichen-product-service:8202` 这组真名，
与真实告警同 fingerprint）。也就是说：脚本取"日志里最后一个恢复页"，取到的是别人的。
改成探针带本轮记号（instance 里带 `tf<pid>`），只认自己那一块；再补 H 项把这个坑钉住。

用法：
    python3 scripts/verify-alert-time-format.py

前置：无。脚本自己起 `alert-forward.py --dry-run`（不连任何 webhook、不碰容器），
跑完自己关。固定载荷里的 startsAt 写死，期望值不依赖运行时刻。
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
START_UTC = "2026-12-21T07:06:23.856Z"
END_UTC = "2026-12-21T07:07:53.856Z"
EXPECT = "2026-12-21 15:06:23"  # 07:06:23Z + 8h
SPAN_EXPECT = "1 分 30 秒"
TAG = "tf{}".format(os.getpid())
INSTANCE = "time-format-probe:{}".format(TAG)
# 别人的一页：真实 AM 告警的时间与持续，用来证明"日志里有别人的页也不许抓错"
NOISE_TIME = "2026-12-30 13:19:02"
NOISE_BLOCK = (
    "【告警恢复】\n"
    "实例：product-service:8202　服务：yichen-product-service\n"
    "开始于：{}（北京时间）\n"
    "持续：37 分 11 秒\n".format(NOISE_TIME)
)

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


def start_forward(extra_env=None):
    """起适配器，且必须确认端口上应答的是这个进程（第九十三轮踩过端口被旧实例占着）。"""
    global proc, log_path
    log_path = os.path.join(tempfile.gettempdir(), "yichen-time-format.log")
    open(log_path, "w", encoding="utf-8").close()
    env = dict(os.environ)
    env.update(extra_env or {})
    out = open(log_path, "a", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, FORWARD, "--dry-run", "--verbose", "--port", str(PORT)],
        stdout=out, stderr=subprocess.STDOUT, env=env,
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


def push(alert):
    payload = {
        "receiver": "local-sink",
        "status": alert.get("status"),
        "alerts": [alert],
        "groupLabels": {"alertname": alert["labels"]["alertname"]},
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


def alert(status, starts_at, ends_at):
    return {
        "status": status,
        "labels": {"alertname": "YichenServiceDown", "application": "yichen-product-service",
                   "instance": INSTANCE, "severity": "critical"},
        "annotations": {"summary": "product-service:8202 已下线"},
        "startsAt": starts_at,
        "endsAt": ends_at,
    }


def read_log():
    with open(log_path, encoding="utf-8") as fp:
        return fp.read()


def pick_block(text, marker, tag):
    """只挑含本轮记号的页，取最后一块；别人的页（AM 投递进来的真实告警）一律跳过。"""
    segs = text.split(marker)
    for seg in reversed(segs[1:]):
        if tag in seg:
            return marker + seg
    return ""


def wait_block(marker, tag, timeout=20):
    """等含本轮记号的那一页落到日志里；等不到就返回空（让判据明确报红）。"""
    deadline = time.time() + timeout
    block = ""
    while time.time() < deadline:
        block = pick_block(read_log(), marker, tag)
        if block:
            time.sleep(0.4)  # 让这一页的后续行（持续行）也落盘
            return pick_block(read_log(), marker, tag) or block
        time.sleep(0.3)
    return block


def started_value(block):
    for line in block.splitlines():
        if line.startswith("开始于："):
            return line[len("开始于："):].strip()
    return None


def check_started(value):
    """三个判据：不是裸 RFC3339 / 时刻对 / 带时区。返回 (bool, bool, bool)。"""
    if value is None:
        return False, False, False
    not_raw = ("T" not in value) and (not value.endswith("Z"))
    right_time = EXPECT in value
    has_zone = ("北京时间" in value) or ("UTC+8" in value)
    return not_raw, right_time, has_zone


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

    if not start_forward():
        bad("A 前置", "适配器没起来（见 {}）".format(log_path))
        return
    ok("A 前置", "适配器起来了（dry-run，pid {}）".format(proc.pid))

    # B/C/D: firing 页
    push(alert("firing", START_UTC, "0001-01-01T00:00:00Z"))
    block = wait_block("【告警触发】", TAG)
    value = started_value(block)
    not_raw, right_time, has_zone = check_started(value)
    print("[INFO] firing 页读到：开始于：{}".format(value))

    if not_raw:
        ok("B firing 页不再是裸 RFC3339", "「开始于」不含 T、不以 Z 结尾")
    else:
        bad("B 仍是裸 RFC3339", "读到 {}（UTC 原串，差 8 小时）".format(value))
    if right_time:
        ok("C firing 页时刻换算对了", "{} == {}Z + 8 小时".format(EXPECT, START_UTC[:19]))
    else:
        bad("C 时刻不对", "期望含 {}，读到 {}".format(EXPECT, value))
    if has_zone:
        ok("D firing 页写明了时区", value)
    else:
        bad("D 没写时区", "读到 {}，值班的人不知道这是哪个时区".format(value))

    # E: resolved 页 + 持续不受影响
    # 先把一段"别人的恢复页"写进日志：模拟 AM 把一条真实告警补投进刚起的 dry-run 适配器
    # （CI run 52683180335 就是这么把 E 打红的——它读到的是 2026-12-30 13:19:02 那条真告警）。
    with open(log_path, "a", encoding="utf-8") as noise_fp:
        noise_fp.write(NOISE_BLOCK)
    push(alert("resolved", START_UTC, END_UTC))
    block2 = wait_block("【告警恢复】", TAG)
    value2 = started_value(block2)
    _, right2, zone2 = check_started(value2)
    span_ok = SPAN_EXPECT in block2
    if right2 and zone2 and span_ok:
        ok("E 恢复页的时间与持续都对", "{} ／ 持续：{}".format(value2, SPAN_EXPECT))
    else:
        bad("E 恢复页不对", "时间={} 持续在不在={}".format(value2, span_ok))

    # H2: 别人的页在我方页之后又到一次（AM 补投真实告警），再挑一次仍必须是我方那条
    with open(log_path, "a", encoding="utf-8") as noise_fp:
        noise_fp.write(NOISE_BLOCK)
    time.sleep(0.3)
    block_after = pick_block(read_log(), "【告警恢复】", TAG)
    if NOISE_TIME in block_after or INSTANCE not in block_after:
        bad("H2 抓到了别人的恢复页",
            "挑到 {}，说明取的是「最后一块」而不是「我方那块」".format(started_value(block_after)))
    else:
        ok("H2 别人的页在后面也照样挑我方",
            "{} 又写了一页在日志末尾，挑到的仍是我方那条".format(NOISE_TIME))

    # F: 进程时区换成 UTC，输出不许跟着变
    stop_forward()
    if not start_forward({"TZ": "UTC"}):
        bad("F 前置", "TZ=UTC 起适配器失败")
    else:
        push(alert("firing", START_UTC, "0001-01-01T00:00:00Z"))
        block3 = wait_block("【告警触发】", TAG)
        value3 = started_value(block3)
        _, right3, zone3 = check_started(value3)
        if right3 and zone3:
            ok("F 进程时区是 UTC 时输出不变", "仍是 {}——时区写死，不跟进程走".format(EXPECT))
        else:
            bad("F 跟着进程时区漂了", "TZ=UTC 时读到 {}，说明用了 astimezone() 而非固定偏移".format(value3))

    # G: 负向（纯函数）：旧格式必须判红
    old_line = "{}T07:06:23".format("2026-12-21")
    not_raw_g, right_g, zone_g = check_started(old_line)
    if not (not_raw_g or right_g or zone_g):
        ok("G 负向：旧格式那一行会被判红", "{} → B/C/D 三项全不满足".format(old_line))
    else:
        bad("G 负向没打中", "旧格式竟然通过了判据：{}/{}/{}".format(not_raw_g, right_g, zone_g))

    # H1: 纯函数——别人的页在我方页前面、后面各来一段，只许挑到我方那块
    mine = "【告警恢复】\n实例：{}　服务：yichen-product-service\n开始于：{}（北京时间）\n持续：{}\n".format(
        INSTANCE, EXPECT, SPAN_EXPECT)
    mixed = NOISE_BLOCK + mine + NOISE_BLOCK
    picked = pick_block(mixed, "【告警恢复】", TAG)
    if INSTANCE in picked and SPAN_EXPECT in picked and NOISE_TIME not in picked:
        ok("H1 混排文本只挑我方那页", "前后各夹一段 {} 的页，仍挑到自己那条".format(NOISE_TIME))
    else:
        bad("H1 挑块挑错了", "挑到的是：{}".format(picked[:80].replace("\n", " / ")))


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
