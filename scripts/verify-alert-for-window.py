#!/usr/bin/env python3
"""闪断到底报不报：`for: 1m` 是不是真的等满一分钟才开始响。

前面十几轮验的全是"响起来之后"——标签对不对、分几页、解除页装谁。
没有一轮验过**不该响的时候真的没响**。而告警噪音的源头恰恰在这儿：
服务重启、发版滚动、一次 GC 卡顿，容器停个三四十秒又回来，
如果 `for` 没生效（或者被谁改成 10s、被 pending 的 `startsAt` 骗过去），
值班手机上就是一片"XX 已下线"，人很快就学会无视它。

这类断言最容易假绿：**"没收到推送"可能只是脚本没在听**。所以必须有对照组——
闪断（35 秒）不报，停够（80 秒）一定报，两次用的是同一条规则、同一个服务。

A 前置：接收端起得来、product-service `up=1`、AM 里没有这条规则的残留；
  （"停"用 `docker pause`：stop 会把 Spring 启动的 30 秒也算进 up=0）
B 闪断 35 秒（冻结）期间，Prometheus 里**见过这条告警进入 pending**——证明它确实被算到了，
  只是没到 firing（不然"没响"可能只是规则压根没匹配）；
C 闪断期间从未见过 firing；
D 闪断 + 恢复 + 观察窗（约 75 秒）里，接收端一条都没收到——AM 那边也没当回事；
E 对照组：停 80 秒，一定 firing，接收端一定收到一页；
F 对照组的 `activeAt` 落在停服务后 45~110 秒之间：`for: 1m` 真的等了一分钟，
  不是"一满足条件就响"（如果是后者，这个数会靠近 0）；
G 收尾：容器在跑、AM 里清空了。

用法：
    python3 scripts/verify-alert-for-window.py

需要：Prometheus 9090、Alertmanager 9093、9099 空闲、product-service 容器在跑。
"""

import json
import os
import traceback
import subprocess
import sys

import sink_guard
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

PROM = "http://127.0.0.1:9090"
AM = "http://127.0.0.1:9093"
ALERT = "YichenServiceDown"
APP = "yichen-product-service"
CONTAINER = "yichen-cloud-product-service-1"
INSTANCE = "product-service:8202"
PORT = 8202
SINK_PORT = int(os.environ.get("SINK_PORT", "9099"))
SINK_OUT = os.environ.get("SINK_OUT", "/tmp/yichen-alerts.jsonl")
HERE = os.path.dirname(os.path.abspath(__file__))
RULES = os.path.join(HERE, "..", "deploy", "prometheus", "rules.yml")

FLAP_SECONDS = 35     # 小于 for: 1m，且小于 scrape 15s 的两倍，能稳定采到 pending
HOLD_SECONDS = 85     # 大于 for: 1m，一定 firing（up=0 要等下一次 scrape 才被看见）
OBSERVE_SECONDS = 75  # 闪断恢复后继续盯着的时长（盖住 group_wait 10s + group_interval 30s）

results = []
own_sink = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def http(method, url, body=None, timeout=20):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, (json.loads(text) if text else None)
    except urllib.error.HTTPError as ex:
        text = ex.read().decode("utf-8")
        try:
            return ex.code, json.loads(text)
        except ValueError:
            return ex.code, {"message": text}
    except (urllib.error.URLError, OSError):
        return None, None


def up_value():
    expr = 'up{{job="yichen-services", instance="{}"}}'.format(INSTANCE)
    q = urllib.parse.urlencode({"query": expr})
    try:
        with urllib.request.urlopen(PROM + "/api/v1/query?" + q, timeout=15) as resp:
            rows = json.loads(resp.read().decode("utf-8"))["data"]["result"]
    except Exception:  # noqa: BLE001
        return None
    return float(rows[0]["value"][1]) if rows else None


def prom_state():
    """这条规则在 Prometheus 里的状态：('pending'|'firing'|'inactive', activeAt)。

    只看 AM 不够——AM 里没有，可能是"AM 没收到"，也可能是"根本不该响"，两件事得分清。
    """
    try:
        with urllib.request.urlopen(PROM + "/api/v1/rules", timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None, None
    for group in data["data"]["groups"]:
        for rule in group["rules"]:
            if rule.get("name") != ALERT:
                continue
            for alert in rule.get("alerts", []):
                if alert.get("labels", {}).get("instance") == INSTANCE:
                    return alert.get("state"), alert.get("activeAt")
            return "inactive", None
    return None, None


def am_alerts():
    q = urllib.parse.urlencode({"filter": 'alertname="{}"'.format(ALERT)})
    try:
        with urllib.request.urlopen(AM + "/api/v2/alerts?" + q, timeout=15) as resp:
            rows = json.loads(resp.read().decode("utf-8")) or []
    except Exception:  # noqa: BLE001
        return []
    return [r for r in rows if r.get("labels", {}).get("instance") == INSTANCE]


def sink_reply():
    try:
        with urllib.request.urlopen("http://127.0.0.1:{}/".format(SINK_PORT), timeout=2) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def ensure_sink():
    reply = sink_reply()
    if reply and reply.get("pid"):
        os.kill(int(reply["pid"]), 9)
        time.sleep(1)
    open(SINK_OUT, "w", encoding="utf-8").close()
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "alert-sink.py"),
                             "--port", str(SINK_PORT), "--out", SINK_OUT],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(20):
        reply = sink_reply()
        if reply and reply.get("pid") == proc.pid:
            sink_guard.ensure(SINK_PORT, SINK_OUT, log_hint="sink 的 stdout/stderr 已丢弃", proc=proc)
            own_sink.append(proc.pid)
            return True
        if proc.poll() is not None:
            return False
        time.sleep(0.5)
    return False


def records_for_us(since_local, since_utc=None):
    """接收端落盘里属于这个实例、且是本次运行的记录。

    `receivedAt` 只看它不够：上一轮遗留的解除通知会在接收端刚起来时补投进来，
    收件时间很新、事件本身是旧的——所以还要拿 `startsAt` 卡一道。
    """
    out = []
    try:
        with open(SINK_OUT, encoding="utf-8") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                record = json.loads(line)
                payload = record.get("payload", {})
                mine = [a for a in payload.get("alerts", [])
                        if a.get("labels", {}).get("instance") == INSTANCE]
                if not mine:
                    continue
                stamp = _parse_local(record.get("receivedAt"))
                if not stamp or stamp < since_local:
                    continue
                if since_utc:
                    starts = [_parse_ts(a.get("startsAt")) for a in mine]
                    if not any(x and x >= since_utc for x in starts):
                        continue
                out.append({"payload": payload, "alerts": mine})
    except FileNotFoundError:
        pass
    return out


def _parse_local(value):
    """接收端的 `receivedAt` 是本地时间、没有时区、秒下面可能带小数。"""
    text = str(value or "").strip().replace("T", " ")
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _parse_ts(value):
    text = str(value or "").strip()
    if not text or text.startswith("0001-"):
        return None
    text = text[:19]
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def docker_state():
    out = subprocess.run(["docker", "inspect", "-f", "{{.State.Status}}", CONTAINER],
                         capture_output=True, text=True).stdout.strip()
    return out


def freeze_service():
    """`docker pause` 而不是 `docker stop`：冻结的窗口就是 up=0 的窗口。

    stop 会连带把启动时间算进 up=0——Spring 起一次要 30 秒，停 35 秒 + 起 30 秒 = 65 秒，
    早就越过 `for: 1m` 了，这轮第一次实跑就因此红在 C（采到 firing）。
    pause 是立即冻结、unpause 立即回血，up=0 的时长才等于我们控制的秒数。
    """
    subprocess.run(["docker", "pause", CONTAINER], capture_output=True, text=True)
    for _ in range(30):
        if docker_state() == "paused":
            return True
        time.sleep(1)
    return False


def thaw_service():
    subprocess.run(["docker", "unpause", CONTAINER], capture_output=True, text=True)
    for _ in range(120):
        st, _body = http("GET", "http://127.0.0.1:{}/actuator/health".format(PORT), timeout=2)
        if st == 200:
            return True
        time.sleep(1)
    return False


def sample(seconds, seen):
    """在 seconds 秒里每 4 秒采一次规则状态，把见到的状态攒进 seen。"""
    deadline = time.time() + seconds
    while time.time() < deadline:
        state, active = prom_state()
        if state:
            seen.setdefault(state, 0)
            seen[state] += 1
            if state == "firing" and active:
                seen.setdefault("firing_at", active)
        time.sleep(4)


def rule_duration():
    """这条规则当前的 `for`（秒）。热加载 200 不代表换上了，所以拿它当判据。"""
    try:
        with urllib.request.urlopen(PROM + "/api/v1/rules", timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    for group in data["data"]["groups"]:
        for rule in group["rules"]:
            if rule.get("name") == ALERT:
                return int(rule.get("duration") or 0)
    return None


def write_rules(content):
    """原地写（截断同一 inode）：`/etc/prometheus/rules.yml` 是单文件 `:ro` 挂载，绑 inode。"""
    data = content if isinstance(content, bytes) else content.encode("utf-8")
    with open(RULES, "r+b") as fp:
        fp.seek(0)
        fp.write(data)
        fp.truncate()
    subprocess.run(["docker", "exec", "yichen-cloud-prometheus-1", "kill", "-HUP", "1"],
                   capture_output=True)


def set_for(content, seconds, tries=3):
    """写进去并确认 `duration` 变了（写和 reload 之间有时序，读到的可能还是上一版）。"""
    for _ in range(tries):
        write_rules(content)
        for _ in range(10):
            if rule_duration() == seconds:
                return True
            time.sleep(1)
    return False


def negative():
    """负向：把 `for` 改成 1s，同样冻结 35 秒就该响——证明 B/C/D 那三项不是"看起来绿"。

    用 1s 而不是 10s：冻结之后第一次 `up=0` 要等抓取超时（10 秒）才记下来，
    35 秒的窗口里留给 `for` 的余量本来就不多，10s 的 for 会擦边不响（这一版先踩过）。
    """
    raw = open(RULES, "rb").read()
    text = raw.decode("utf-8")
    head = text.index("- alert: " + ALERT)
    tail = text.index("for: 1m", head)
    tight = text[:tail] + "for: 1s" + text[tail + len("for: 1m"):]
    try:
        if not set_for(tight, 1):
            print("[FAIL] 负向：for 没改成 1s（duration={}）".format(rule_duration()))
            return 1
        open(SINK_OUT, "w", encoding="utf-8").close()
        since = datetime.now()
        since_utc = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=30)
        print("[..] 负向：for=1s，照样只冻结 {} 秒".format(FLAP_SECONDS))
        if not freeze_service():
            print("[FAIL] 负向：冻不住")
            return 1
        seen = {}
        # 冻结比正向多 20 秒：up=0 要等下一次 scrape（timeout 10s）才被看见，
        # for 只有 10s，35 秒的窗口太贴边——给足余量，负向只关心"会不会响"
        sample(FLAP_SECONDS + 20, seen)
        thaw_service()
        sample(20, seen)
        got = records_for_us(since, since_utc)
        firing = [r for r in got if r["payload"].get("status") == "firing"]
        if seen.get("firing") and firing:
            print("[PASS] 负向符合预期：for 收成 1s 后，冻结 {} 秒就 firing、接收端收到 {} 页"
                  " → B/C/D 会红".format(FLAP_SECONDS, len(firing)))
            return 0
        print("[FAIL] 负向没按预期响：firing 采样 {} 次、接收端 {} 页".format(
            seen.get("firing", 0), len(firing)))
        return 1
    finally:
        if not set_for(raw, 60):
            print("[FAIL] 负向：for 没还原回 1m（{}），需要人工确认".format(rule_duration()))


def finish():
    if docker_state() == "paused":
        thaw_service()
    for pid in own_sink:
        try:
            os.kill(int(pid), 9)
        except OSError:
            pass


def main():
    negative_mode = "--negative" in sys.argv
    if not ensure_sink():
        print("[FAIL] 接收端 9099 起不来")
        return 1
    if docker_state() != "running":
        print("[FAIL] {} 起跑前不在跑".format(CONTAINER))
        return 1
    if up_value() != 1:
        print("[FAIL] {} 起跑前 up != 1".format(INSTANCE))
        return 1
    # 上一次跑留下的 firing 要等 resolve_timeout(1m) 才散，别把它当成"这次不干净"
    deadline = time.time() + 120
    while am_alerts() and time.time() < deadline:
        print("[..] AM 里还有 {} 的残留，等它自己散掉".format(INSTANCE))
        time.sleep(10)
    if am_alerts():
        print("[FAIL] AM 里还有 {} 的残留告警，先清干净".format(INSTANCE))
        return 1
    if negative_mode:
        return negative()
    since = datetime.now()
    since_utc = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=30)
    print("[..] 前置就绪：up=1、AM 干净、接收端占了 9099")

    # ---- 闪断：停 35 秒（< for: 1m）----
    print("[..] 闪断：冻结 {} 秒（up=0 的窗口就是这 {} 秒）".format(FLAP_SECONDS, FLAP_SECONDS))
    if not freeze_service():
        bad("闪断期间容器真的冻结了", "docker pause 之后状态还不是 paused")
        return 1
    seen = {}
    t_stop = time.time()
    sample(FLAP_SECONDS, seen)
    if not thaw_service():
        bad("闪断期间容器真的冻结了", "unpause 之后 health 起不来")
        return 1
    t_up = time.time()
    print("[..] 停 {} 秒后起回来，用时 {} 秒；继续观察 {} 秒".format(
        FLAP_SECONDS, int(t_up - t_stop - FLAP_SECONDS), OBSERVE_SECONDS))
    sample(OBSERVE_SECONDS, seen)

    pending = seen.get("pending", 0)
    if pending:
        ok("B 闪断期间规则确实进入过 pending",
           "采到 {} 次 pending（说明规则匹配到了，只是没等满）".format(pending))
    else:
        bad("B 闪断期间规则确实进入过 pending",
            "一次都没采到 pending（见过 {}）——「没报警」可能是规则压根没匹配".format(
                {k: v for k, v in seen.items() if k in ("inactive", "firing")}))

    if seen.get("firing"):
        bad("C 闪断期间从未 firing", "采到 {} 次 firing，firing_at={}".format(
            seen["firing"], seen.get("firing_at")))
    else:
        ok("C 闪断期间从未 firing", "停 {} 秒 < for: 1m".format(FLAP_SECONDS))

    got = records_for_us(since, since_utc)
    if got:
        detail = "；".join("{} 页 {} 条".format(p.get("status"), len(a)) for p, a in
                          [(r["payload"], r["alerts"]) for r in got])
        bad("D 闪断没惊动接收端", "收到 {} 页：{}".format(len(got), detail))
    else:
        ok("D 闪断没惊动接收端", "停 {} 秒 + 恢复后观察 {} 秒，一条都没有".format(
            FLAP_SECONDS, OBSERVE_SECONDS))

    # ---- 对照组：停 80 秒（> for: 1m），必须响 ----
    print("[..] 对照组：冻结 {} 秒，必须响".format(HOLD_SECONDS))
    if not freeze_service():
        bad("E 对照组真的响了（停满 for 之后）", "docker pause 之后状态还不是 paused")
        return 1
    t_hold = time.time()
    seen_hold = {}
    sample(HOLD_SECONDS, seen_hold)
    # 采到 firing 不等于 AM 推出了：group_wait 10s + 一次 HTTP 投递。
    # 必须**还冻着**再等一会儿——一解冻 up 回 1，AM 手里就只剩解除通知了。
    deadline = time.time() + 60
    while time.time() < deadline:
        sample(5, seen_hold)
        if seen_hold.get("firing") and any(
                p["payload"].get("status") == "firing" for p in records_for_us(since, since_utc)):
            break
    fired_at = seen_hold.get("firing_at")
    base = datetime.fromtimestamp(t_hold, timezone.utc).replace(tzinfo=None)
    # 只算**对照组这次**的 firing 页：闪断如果漏出过 firing（就是 C 该红的那种情况），
    # 它的 startsAt 比 t_hold 早一大截，混进来会让 F 算出负数
    fire_pages = []
    for page in records_for_us(since, since_utc):
        if page["payload"].get("status") != "firing":
            continue
        for alert in page["alerts"]:
            start = _parse_ts(alert.get("startsAt"))
            if start and start >= base - timedelta(seconds=10):
                fire_pages.append(page)
                break
    if fire_pages and seen_hold.get("firing"):
        ok("E 对照组真的响了（停满 for 之后）",
           "Prometheus 里 firing、接收端收到 {} 页".format(len(fire_pages)))
    else:
        bad("E 对照组真的响了（停满 for 之后）",
            "firing 采样 {} 次、接收端 {} 页——「闪断没报」就无从对比了".format(
                seen_hold.get("firing", 0), len(fire_pages)))

    # 用**载荷里**的 startsAt，不用 prom 的 activeAt：第一百零九/一十一轮实测过，
    # 载荷里的 startsAt 是 `for` 满足之后才起算的；activeAt 是 pending 开始，两者差一个 for。
    payload_start = None
    for page in fire_pages:
        for alert in page["alerts"]:
            payload_start = payload_start or _parse_ts(alert.get("startsAt"))
    start_at = payload_start or _parse_ts(fired_at)
    delay = (start_at - base).total_seconds() if start_at else None
    if delay is None:
        bad("F startsAt 落在停服务后 40~130 秒（for 真的等了一分钟）", "拿不到 startsAt")
    elif 40 <= delay <= 130:
        ok("F startsAt 落在停服务后 40~130 秒（for 真的等了一分钟）",
           "停服务 {} 秒后才开始算（for: 1m + scrape 15s）".format(int(delay)))
    else:
        bad("F startsAt 落在停服务后 40~130 秒（for 真的等了一分钟）",
            "只等了 {} 秒——for 没生效或被人改短了".format(int(delay)))

    if thaw_service():
        ok("G 收尾：容器在跑", "health 200，up={}".format(up_value()))
    else:
        bad("G 收尾：容器在跑", "起不回来")
    return 0


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    except Exception:  # noqa: BLE001  别让异常把最后那行汇总也吞掉
        traceback.print_exc()
    finally:
        finish()
        passed = sum(1 for r in results if r[0])
        print("\n=== {}/{} 通过 ===".format(passed, len(results)))
        for good, name, detail in results:
            if not good:
                print("  红：{} — {}".format(name, detail))
        sys.exit(code if code else (0 if passed == len(results) else 1))
