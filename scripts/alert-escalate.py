#!/usr/bin/env python3
"""消息到了群里，但没人管——135：把"时间"这个维度补上。

134 证明了消息真的到了群：按渠道记账，渠道哑了用另一条喊。可"到了群"和"有人处理"
之间还隔着一层：`repeat_interval: 1h` 只是把同一页再推给同一批人，推一百次也不会
变成"另一个人来看一眼"。半夜三点、值班的人睡着了、消息落在没人看的群里——
消息在，故障在，没有人管。

飞书的群机器人没有 ack，问不到"有没有人看"。所以只能按**时间**升级：一条告警
持续超过阈值还没恢复，就换一个出口、换一套话说一遍。三条规矩缺一不可：

1. 按时间（`now - startsAt - 钟差 + 规则的 for`），不按推了几次；
2. 同一个 fingerprint 只升级一次（否则升级本身也变成噪声）；
3. 恢复后清账——再响是**新的**一次故障，应该能再升级一次。

145：这个减法跨了两台机器的钟，所以它自己带尺子（`--prom` 校准，见
`docs/design/escalate-owns-its-ruler.md`）。校准未知或过期时取上界 `+--skew-slack`：
宁可早喊一声，不肯晚喊——多一条消息可恢复，漏掉一条已经 10 分钟没人管的告警不行。

用法（常驻）：

    scripts/alert-escalate.py                       # 监听 :9103，/metrics + /status
    scripts/alert-escalate.py --after 600 --to http://127.0.0.1:9100/alert?channel=dingtalk

147：升级一次就真有人管了吗？没有。这一层是把"一次"改成"一层一层往上加"：
`--after` 是第一级的门槛，`--after2` 是第二级；每一级各喊**一次**，第二级的文案
是另一句话（"第二次升级"），不是把第一页再发一遍——不然第二次也照样淹掉。
阶梯必须递增，`--after2 <= --after` 直接当没配第二级：不猜它想干嘛。

148：升级记账原来只在内存里。进程一重启，`TRACKED` 全空，AM 里那批还 active 的
告警从第 0 级重新爬——已经喊过第一级、第二级的，会被**再喊一遍**。实测：起一个
（`--after 5 --after2 20 --dry-run`）灌一条告警，5 秒喊一级、20 秒喊二级；kill 掉
再起，同一份载荷在 27 秒时又喊了一次二级。所以账要落到 `--state-file`（原子写，
键含 `startsAt`：同一 fingerprint 恢复后又响是**新的一次故障**，不许继承旧级数）。

运维端点：
    GET /metrics   Prometheus 文本格式（tracked / sent_total / oldest_seconds / polls_total
                   / skew_seconds / calibrated_age_seconds / level2_total / max_level
                   / state_restored）
    GET /status    JSON：正在跟踪哪些、各自多久（含判据依据）、升级过几次、钟差与 for 表的状态
    GET /health    最近一轮轮询成功即 200，连续失败则 503

退出：SIGTERM / SIGINT，退出前不补发任何东西。
"""

import argparse
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 探针不是故障：心跳的 startsAt 永远很早，不排除就会每次轮询都升级一条
# "心跳已经三天没人管"。severity=none 同理（它本来就不是给人处理的）。
PROBE_ALERTS = {"YichenWatchdog"}
PROBE_SEVERITY = {"none"}

ARGS = None
LOCK = threading.Lock()
TRACKED = {}
# 静默账：这条在静默里被按住了多久。升级时要把这段时间单独说出来——
# 155 量过，静默到期第一轮轮询就够门槛，文案写「已经 11 分钟没人管」，
# 可那 11 分钟里群里一条消息都没有。"没人管"和"没人被告知"是两件事，两个责任人。
SILENCED = {}
SILENCED_RESTORED = 0
STATS = {"sent": 0, "sent2": 0, "polls": 0, "lastPollOk": 0, "lastPollAt": 0.0,
         "oldest": 0.0, "forUnknown": 0, "silencedSeen": 0}
STOP = threading.Event()

# 判据在减两台机器的钟：SKEW 给判据用（--inject-skew 会盖它），SKEW_REAL 是实测值
# （任何开关都不改它，反证开关只该影响被反证的那条判据——143 的教训）。
SKEW = 0.0
SKEW_REAL = None
SKEW_AT = 0.0
SKEW_RTT = 0.0
SKEW_ERR = ""

# startsAt 是"for 满足"的时刻，不是"故障开始"：起算点要把它加回去。
# 表从 Prometheus 的规则表来（AM 不转发 activeAt，只能翻译回去）。
FOR_TABLE = {}
FOR_AT = 0.0
FOR_ERR = ""

# 升级记账要跨重启：内存里那份一重启就没了，已经喊过的会被再喊一遍。
# 状态文件是"只用来少喊"的：读不出来就当没有（宁可多喊一声，不能漏喊）。
STATE_LOADED = 0
STATE_SAVED = 0
STATE_AT = 0.0
STATE_ERR = ""


def log(msg):
    stamp = datetime.now().strftime("%H:%M:%S")
    print("[escalate] {} {}".format(stamp, msg), flush=True)


def http_json(url, timeout=10):
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def http_post(url, payload, timeout=10):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as exc:
        return None, str(exc)


def parse_time(text):
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def fingerprint(labels):
    """一条告警的身份：标签全量排序。不用 annotations——AM 会往里补 resolved 时间之类。"""
    parts = ["{}={}".format(k, labels[k]) for k in sorted(labels)]
    return "|".join(parts)


def is_probe(labels):
    return (labels.get("alertname") in PROBE_ALERTS
            or labels.get("severity") in PROBE_SEVERITY)


def track_key(fp, starts_at):
    """跟踪表的键：fingerprint + startsAt。

    只按 fingerprint 的话，一条告警恢复后又响（AM 换了新的 startsAt）会被当成
    "那条已经升级过的"，从此再也不会升级。加上 startsAt 才是"这一次故障"。
    """
    return "{}@{}".format(fp, starts_at or "")


# ---------------------------------------------------------------- 升级记账落盘
def load_state():
    """启动时读回记账。读不出来就当没有：这是"少喊"用的，不是判据。"""
    global STATE_LOADED, STATE_ERR, STATE_AT, SILENCED_RESTORED
    if not ARGS.state_file or ARGS.blind_state:
        return
    try:
        with open(ARGS.state_file, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        STATE_AT = time.time()
        return
    except (OSError, ValueError) as exc:
        STATE_ERR = "{}: {}".format(type(exc).__name__, exc)
        log("读状态文件失败（当没有处理）：{}".format(STATE_ERR))
        return
    entries = (data or {}).get("entries") or {}
    saved = float((data or {}).get("savedAt") or 0)
    if time.time() - saved > ARGS.state_ttl:
        STATE_ERR = "状态文件太老（{:.0f} 秒前写的）".format(time.time() - saved)
        log("不读状态文件：{}".format(STATE_ERR))
        return
    restored = 0
    for key, item in entries.items():
        level = int(item.get("level") or 0)
        if level <= 0:
            continue
        TRACKED[key] = {"first": time.time(), "escalated": float(item.get("escalatedAt") or 0),
                        "level": level, "level2": float(item.get("level2At") or 0),
                        "escalatedAge": float(item.get("escalatedAge") or 0), "absent": 0,
                        "alertname": item.get("alertname", "?"),
                        "instance": item.get("instance", ""), "age": 0.0,
                        "why": "从状态文件恢复（第 {} 级）".format(level)}
        restored += 1
    STATE_LOADED = restored
    SILENCED_RESTORED = 0
    # 静默账也在这份文件里：引擎重启后，静默到期那句文案才不至于把"没人被告知"抹掉。
    restored_sil = 0
    if not ARGS.blind_silence:
        for fp, item in ((data or {}).get("silenced") or {}).items():
            first = float(item.get("first") or 0)
            if first <= 0:
                continue
            seconds = max(float(item.get("seconds") or 0.0), time.time() - first)
            with LOCK:
                SILENCED[fp] = {"first": first, "last": float(item.get("last") or first),
                                "seconds": seconds, "absent": 0,
                                "alertname": item.get("alertname", "?"),
                                "instance": item.get("instance", ""),
                                "silenceIds": list(item.get("silenceIds") or [])}
            restored_sil += 1
        with LOCK:
            STATS["silencedSeen"] += restored_sil
        SILENCED_RESTORED = restored_sil
    STATE_AT = time.time()
    log("从状态文件恢复了 {} 条升级记账、{} 条静默账（{}）".format(
        restored, restored_sil, ARGS.state_file))


def save_state():
    """原子写：先写临时文件再 replace，中途被 kill 也不会留下半个 JSON。"""
    global STATE_SAVED, STATE_AT, STATE_ERR
    if not ARGS.state_file or ARGS.blind_state:
        return
    rows, _stats = snapshot()
    entries = {}
    for key, item in rows.items():
        if item["level"] <= 0:
            continue
        entries[key] = {"level": item["level"], "escalatedAt": item["escalated"],
                        "escalatedAge": item.get("escalatedAge", 0.0),
                        "level2At": item.get("level2", 0.0),
                        "alertname": item["alertname"], "instance": item["instance"]}
    silenced = {}
    if not ARGS.blind_silence:
        for fp, item in snapshot_silenced().items():
            silenced[fp] = {"first": item["first"], "last": item.get("last", item["first"]),
                            "seconds": item.get("seconds", 0.0),
                            "silenceIds": list(item.get("silenceIds") or []),
                            "alertname": item.get("alertname", "?"),
                            "instance": item.get("instance", "")}
    payload = {"version": 2, "savedAt": time.time(), "entries": entries,
               "silenced": silenced}
    tmp = "{}.tmp".format(ARGS.state_file)
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        os.replace(tmp, ARGS.state_file)
        STATE_SAVED = len(entries)
        STATE_AT = time.time()
        STATE_ERR = ""
    except OSError as exc:
        STATE_ERR = "{}: {}".format(type(exc).__name__, exc)
        log("写状态文件失败：{}".format(STATE_ERR))


# ---------------------------------------------------------------- 钟差校准
def measure_skew():
    """量本机与 Prometheus 的钟差：返回 (skew, rtt, err)。

    `time()` 是 scalar，值在 `result[1]`——写成 `result[0]["value"]` 会报
    `'float' object is not subscriptable`（144 踩过）。
    """
    base = time.time()
    url = "{}/api/v1/query?{}".format(
        ARGS.prom, urllib.parse.urlencode({"query": "time()"}))
    try:
        data = http_json(url, timeout=5)
        rtt = time.time() - base
        payload = data.get("data") or {}
        result = payload.get("result") or []
        if payload.get("resultType") != "scalar" or len(result) < 2:
            return None, rtt, "time() 不是 scalar：{}".format(str(result)[:80])
        return float(result[1]) - (base + rtt / 2.0), rtt, ""
    except Exception as exc:  # noqa: BLE001
        return None, time.time() - base, "{}: {}".format(type(exc).__name__, exc)


def calibrate_once():
    """量一次。量不到只记错、保留旧值——把它当 0 就是 145 之前的状态。"""
    global SKEW, SKEW_REAL, SKEW_AT, SKEW_RTT, SKEW_ERR
    if ARGS.blind_calibrate:
        return
    skew, rtt, err = measure_skew()
    if skew is None:
        SKEW_ERR = err
        return
    SKEW = skew
    SKEW_REAL = skew
    SKEW_AT = time.time()
    SKEW_RTT = rtt
    SKEW_ERR = ""


def calibrate_loop():
    while not STOP.is_set():
        calibrate_once()
        STOP.wait(ARGS.calibrate_interval)


def judge_skew():
    """这次判据能减多少：(skew 或 None, 说明)。None 表示不知道，调用方取上界。"""
    if ARGS.blind_calibrate:
        return None, "未校准：--blind-calibrate"
    if SKEW_REAL is None:
        return None, "未校准（校准源 {} 还没成功过：{}）".format(
            ARGS.prom, SKEW_ERR or "-")
    age_cal = time.time() - SKEW_AT
    if age_cal > ARGS.calibrate_stale:
        return None, "校准 {:.0f} 秒没更新（上限 {:.0f} 秒）".format(
            age_cal, ARGS.calibrate_stale)
    return SKEW, "钟差 {:+.3f} 秒（校准 {:.0f} 秒前）".format(SKEW, age_cal)


def fetch_rules():
    """按 alertname 建 for 时长表。查不到就保留旧表并记错——空表会让每条都按 0 加。"""
    global FOR_TABLE, FOR_AT, FOR_ERR
    url = "{}/api/v1/rules?type=alert".format(ARGS.prom)
    try:
        data = http_json(url, timeout=5)
    except Exception as exc:  # noqa: BLE001
        FOR_ERR = "{}: {}".format(type(exc).__name__, exc)
        return
    table = {}
    for group in ((data.get("data") or {}).get("groups") or []):
        for rule in group.get("rules") or []:
            name = rule.get("name")
            if not name:
                continue
            try:
                table[name] = float(rule.get("duration") or 0)
            except (TypeError, ValueError):
                continue
    if not table:
        FOR_ERR = "规则表是空的（{}）".format(url)
        return
    FOR_TABLE = table
    FOR_AT = time.time()
    FOR_ERR = ""


def rules_loop():
    while not STOP.is_set():
        fetch_rules()
        STOP.wait(ARGS.rules_interval)


def for_of(alertname):
    """(秒, 说明)：这条规则的 for 有多长。查不到按 0 加，不猜、不默认 60。"""
    if ARGS.blind_for:
        return 0.0, ""
    if not alertname:
        return 0.0, ""
    if alertname in FOR_TABLE:
        seconds = FOR_TABLE[alertname]
        return seconds, "起算点 +{:.0f} 秒（for {:.0f} 秒）".format(seconds, seconds)
    with LOCK:
        STATS["forUnknown"] += 1
    return 0.0, "查不到 {} 的 for（规则表 {} 条：{}）".format(
        alertname, len(FOR_TABLE), FOR_ERR or "没报错但也没有这个名")


def judge_age(now, started, alertname=""):
    """(age, 说明)：跨机器的时间差要减钟差；不知道就取上界，宁可早喊一声。
    再把规则的 for 加回去：startsAt 是"for 满足"的时刻，不是"故障开始"。"""
    skew, why = judge_skew()
    if skew is None:
        age = now - started + ARGS.skew_slack
        why = "{}，按上界 +{:.0f} 秒算".format(why, ARGS.skew_slack)
    else:
        age = now - started - skew
    extra, why_for = for_of(alertname)
    if why_for:
        why = "{}，{}".format(why, why_for)
    return age + extra, why


def next_level(age):
    """这条现在该喊到第几级：0 = 还不够格，1 = --after，2 = --after2。

    `--after2 <= --after` 当没配第二级（递增是它唯一说得通的样子），
    `--blind-level2` 是反证开关：回到"升一次就完"。
    """
    first = age > ARGS.after
    if ARGS.blind_level2 or ARGS.after2 <= ARGS.after:
        return 1 if first else 0
    if age > ARGS.after2:
        return 2
    return 1 if first else 0


def fetch_firing():
    """从 AM 拿告警，返回 (要升级的, 正在静默里的)。

    要升级的：`state == "active"`、非探针、startsAt 解析得出来、年龄不为负。
    正在静默里的：`state == "suppressed"` 且 `silencedBy` 非空——它不升级，
    但"这条在静默里"本身要记账：静默到期时文案得说清楚哪段时间是静的（155 的债）。
    `--blind-silence` 是反证开关：不记这笔账，回到"文案看不出静默过"的样子。
    """
    data = http_json("{}/api/v2/alerts".format(ARGS.am))
    now = time.time()
    out = []
    silenced = []
    for alert in data or []:
        labels = alert.get("labels") or {}
        if is_probe(labels):
            continue
        status = alert.get("status") or {}
        state = status.get("state")
        ids = status.get("silencedBy") or []
        if state == "suppressed" and ids:
            if not ARGS.blind_silence:
                silenced.append((fingerprint(labels), labels,
                                 alert.get("annotations") or {}, list(ids)))
            continue
        if state != "active":
            continue
        started = parse_time(alert.get("startsAt"))
        if started is None:
            continue
        age, why = judge_age(now, started, labels.get("alertname", ""))
        if age < 0:
            # startsAt 在未来：载荷或时钟不对，这种不该拿去升级（否则一升级就是负分钟）
            log("跳过 startsAt 在未来的告警 {}（{:.0f} 秒后；{}）".format(
                labels.get("alertname", "?"), -age, why))
            continue
        out.append((fingerprint(labels), labels, alert.get("annotations") or {},
                    age, alert.get("startsAt"), why))
    return out, silenced


def silence_note(silence):
    """静默账 → 一句话：这段"没人管"里有多少其实是"没人被告知"。

    短于 30 秒不写：一句「其中约 3 秒它在静默里」只会让人更糊涂。
    """
    if not silence:
        return ""
    seconds = silence.get("seconds", 0.0)
    if seconds < 30:
        return ""
    if seconds >= 60:
        span = "{:.0f} 分钟".format(seconds / 60.0)
    else:
        span = "{:.0f} 秒".format(seconds)
    ids = list(silence.get("silenceIds") or [])
    tag = "、".join("静默 " + item[:8] for item in ids) or "静默"
    return ("　其中约 {}它在静默里（{}）：那段时间群里没有消息，不是没人管，"
            "是没人被告知。".format(span, tag))


def escalation_payload(labels, annotations, age, starts_at, level=1, silence=None):
    """升级文案不是"再发一遍同一页"，而是另一句话：它已经多久没人管了。

    alertname 保持原值——人一眼要能对上这是哪条；区分靠 summary 前缀。
    endsAt 给零值：这是"正在发生"，不是恢复。
    level 2 是另一句话（"第二次升级"）：第二级如果只是把第一级再发一遍，
    那第二次照样会被淹——这一层要的正是"换个说法再喊一个人"。
    """
    minutes = int(age // 60)
    merged = dict(labels)
    merged["escalated"] = "true" if level <= 1 else "2"
    head = "【升级】" if level <= 1 else "【二次升级】"
    tail = ("同一页不再重复推给同一批人，换成另一条出口说一遍。" if level <= 1 else
            "上一次升级也已经过去很久，这次换成「二次升级」的说法再喊一遍。")
    note = {
        "summary": "{}{}".format(head, annotations.get("summary")
                                 or labels.get("alertname", "告警")),
        "description": "{}　这条已经持续 {} 分钟没有恢复，也没有人处理。{}{}".format(
            annotations.get("description") or "", minutes, tail, silence_note(silence)),
    }
    return {
        "version": "4",
        "status": "firing",
        "alerts": [{
            "status": "firing",
            "labels": merged,
            "annotations": note,
            "startsAt": starts_at,
            "endsAt": "0001-01-01T00:00:00Z",
            "generatorURL": "alert-escalate",
        }],
    }


def poll_once():
    """跑一轮：读 AM、升级该升级的、清掉已经恢复的账。"""
    try:
        firing, silenced = fetch_firing()
    except Exception as exc:  # noqa: BLE001
        with LOCK:
            STATS["polls"] += 1
            STATS["lastPollOk"] = 0
            STATS["lastPollAt"] = time.time()
        log("读 AM 失败：{}".format(exc))
        return

    now = time.time()
    seen = set()
    oldest = 0.0
    for fp, labels, annotations, age, starts_at, why in firing:
        key = track_key(fp, starts_at)
        seen.add(key)
        oldest = max(oldest, age)
        with LOCK:
            entry = TRACKED.get(key)
            if entry is None:
                TRACKED[key] = {"first": now, "escalated": 0.0, "level": 0, "level2": 0.0,
                                "escalatedAge": 0.0, "absent": 0,
                                "alertname": labels.get("alertname", "?"),
                                "instance": labels.get("instance", ""),
                                "age": age, "why": why}
                log("开始跟踪 {}（已经 {:.0f} 秒）".format(labels.get("alertname", "?"), age))
                entry = TRACKED[key]
            entry["absent"] = 0
            entry["age"] = age
            entry["why"] = why
            level_now = entry["level"]
        # 每级只喊一次：已经喊到这一级（或更高）就不再喊。
        # 这一条要在重启后也成立，所以 level 会跟着 --state-file 一起落盘。
        want = next_level(age)
        if want <= level_now:
            continue
        payload = escalation_payload(labels, annotations, age, starts_at, want,
                                     SILENCED.get(fp))
        if ARGS.dry_run:
            log("[dry-run] 该{} {}（{:.0f} 秒；{}）：{} {}".format(
                "升级" if want <= 1 else "二次升级",
                labels.get("alertname", "?"), age, why, labels.get("instance", "-"),
                annotations.get("summary", "")))
            with LOCK:
                TRACKED[key]["level"] = want
                if want <= 1:
                    TRACKED[key]["escalated"] = now
                    TRACKED[key]["escalatedAge"] = age
                    STATS["sent"] += 1
                else:
                    TRACKED[key]["level2"] = now
                    STATS["sent2"] += 1
            continue
        code, body = http_post(ARGS.to, payload)
        if code in (200, 202, 204):
            with LOCK:
                TRACKED[key]["level"] = want
                if want <= 1:
                    TRACKED[key]["escalated"] = now
                    TRACKED[key]["escalatedAge"] = age
                    STATS["sent"] += 1
                else:
                    TRACKED[key]["level2"] = now
                    STATS["sent2"] += 1
            # 日志带 instance：同一条告警名可能落在很多台上，光看名字分不清
            # 升级的到底是哪一台，验证脚本也没法按它数「只升级了一次」。
            # 第二级用「二次升级」起头：它和第一级是两件事，日志里也要能分开数。
            if want <= 1:
                log("已升级 {}（{:.0f} 分钟没人管；{}）：{} HTTP {}".format(
                    labels.get("alertname", "?"), age / 60.0, why,
                    labels.get("instance", "-"), code))
            else:
                log("二次升级 {}（{:.0f} 分钟没人管；{}）：{} HTTP {}".format(
                    labels.get("alertname", "?"), age / 60.0, why,
                    labels.get("instance", "-"), code))
        else:
            # 不记账：没发出去就不是"升级过了"，下一轮还要再试
            log("升级失败 {}：HTTP {} {}".format(labels.get("alertname", "?"), code,
                                            (body or "")[:120]))

    # 清账：连续 --idle-clear 轮没出现，就当它恢复了
    with LOCK:
        for key in list(TRACKED):
            if key in seen:
                continue
            TRACKED[key]["absent"] += 1
            if TRACKED[key]["absent"] >= ARGS.idle_clear:
                gone = TRACKED.pop(key)
                if gone["level"] > 0:
                    log("清账（已恢复，升到第 {} 级）：{}".format(gone["level"],
                                                            gone["alertname"]))
        # 静默账：这条在静默里被按住了多久。它自己不升级，但升级文案必须把这段时间
        # 单独说出来——否则「已经 11 分钟没人管」会把静默的 10 分钟也算进"没人管"里。
        if not ARGS.blind_silence:
            silenced_fp = set()
            for fp, labels, _ann, ids in silenced:
                silenced_fp.add(fp)
                entry = SILENCED.get(fp)
                if entry is None:
                    SILENCED[fp] = {"first": now, "last": now, "seconds": 0.0,
                                    "absent": 0,
                                    "alertname": labels.get("alertname", "?"),
                                    "instance": labels.get("instance", ""),
                                    "silenceIds": list(ids)}
                    STATS["silencedSeen"] += 1
                    log("记下静默账 {}（{}）：它不升级，但这段账要算进文案".format(
                        labels.get("alertname", "?"),
                        "、".join("静默 " + item[:8] for item in ids)))
                else:
                    entry["last"] = now
                    entry["seconds"] = now - entry["first"]
                    entry["absent"] = 0
                    merged = list(dict.fromkeys(list(entry.get("silenceIds") or [])
                                                + list(ids)))
                    entry["silenceIds"] = merged
            for fp in list(SILENCED):
                if fp in silenced_fp:
                    continue
                SILENCED[fp]["absent"] += 1
                if SILENCED[fp]["absent"] >= ARGS.idle_clear:
                    SILENCED.pop(fp)
        STATS["polls"] += 1
        STATS["lastPollOk"] = 1
        STATS["lastPollAt"] = now
        STATS["oldest"] = oldest
    # 落了盘才叫"重启不会重喊"：放在 LOCK 外面（save_state 自己会拿 LOCK）
    save_state()


def snapshot():
    with LOCK:
        rows = {fp: dict(v) for fp, v in TRACKED.items()}
        stats = dict(STATS)
    return rows, stats


def snapshot_silenced():
    with LOCK:
        return {fp: dict(v) for fp, v in SILENCED.items()}


def render_metrics():
    rows, stats = snapshot()
    lines = [
        "# HELP yichen_alert_escalation_tracked 正在跟踪的告警条数",
        "# TYPE yichen_alert_escalation_tracked gauge",
        "yichen_alert_escalation_tracked {}".format(len(rows)),
        "# HELP yichen_alert_escalation_sent_total 升级过几次",
        "# TYPE yichen_alert_escalation_sent_total counter",
        "yichen_alert_escalation_sent_total {}".format(stats["sent"]),
        "# HELP yichen_alert_escalation_level2_total 二次升级过几次"
        "（第二次也喊了还没人管的那条）",
        "# TYPE yichen_alert_escalation_level2_total counter",
        "yichen_alert_escalation_level2_total {}".format(stats["sent2"]),
        "# HELP yichen_alert_escalation_max_level 当前跟踪的告警里最高喊到了第几级"
        "（0 = 都还没到 --after）",
        "# TYPE yichen_alert_escalation_max_level gauge",
        "yichen_alert_escalation_max_level {}".format(
            max([v["level"] for v in rows.values()] or [0])),
        "# HELP yichen_alert_escalation_state_restored 启动时从状态文件恢复了几条升级记账",
        "# TYPE yichen_alert_escalation_state_restored gauge",
        "yichen_alert_escalation_state_restored {}".format(STATE_LOADED),
        "# HELP yichen_alert_escalation_state_entries 最近一次落盘里记着几条"
        "（0 = 没配 --state-file 或还没落过盘）",
        "# TYPE yichen_alert_escalation_state_entries gauge",
        "yichen_alert_escalation_state_entries {}".format(STATE_SAVED),
        "# HELP yichen_alert_escalation_silenced_tracked 正在静默里、已经记上账的告警条数"
        "（它们不升级，但到期升级时文案要说清哪段是静的）",
        "# TYPE yichen_alert_escalation_silenced_tracked gauge",
        "yichen_alert_escalation_silenced_tracked {}".format(len(SILENCED)),
        "# HELP yichen_alert_escalation_silenced_seconds_max 静默账里最长的一段（秒）",
        "# TYPE yichen_alert_escalation_silenced_seconds_max gauge",
        "yichen_alert_escalation_silenced_seconds_max {:.3f}".format(
            max([v.get("seconds", 0.0) for v in SILENCED.values()] or [0.0])),
        "# HELP yichen_alert_escalation_silenced_seen_total 一共给多少条不同告警记过静默账",
        "# TYPE yichen_alert_escalation_silenced_seen_total counter",
        "yichen_alert_escalation_silenced_seen_total {}".format(stats["silencedSeen"]),
        "# HELP yichen_alert_escalation_oldest_seconds 最老的那条 active 已经多久（没有则 0）",
        "# TYPE yichen_alert_escalation_oldest_seconds gauge",
        "yichen_alert_escalation_oldest_seconds {:.3f}".format(stats["oldest"]),
        "# HELP yichen_alert_escalation_polls_total 轮询次数",
        "# TYPE yichen_alert_escalation_polls_total counter",
        "yichen_alert_escalation_polls_total {}".format(stats["polls"]),
        "# HELP yichen_alert_escalation_last_poll_success 最近一轮读 AM 成功为 1",
        "# TYPE yichen_alert_escalation_last_poll_success gauge",
        "yichen_alert_escalation_last_poll_success {}".format(stats["lastPollOk"]),
        "# HELP yichen_alert_escalation_skew_seconds 本机与 Prometheus 的钟差"
        "（startsAt 是它打的，判据在减它；没校准过报 NaN）",
        "# TYPE yichen_alert_escalation_skew_seconds gauge",
        "yichen_alert_escalation_skew_seconds {}".format(
            "NaN" if SKEW_REAL is None else "{:.3f}".format(SKEW_REAL)),
        "# HELP yichen_alert_escalation_calibrated_age_seconds 钟差校准值多久没更新"
        "（从未成功报 NaN）",
        "# TYPE yichen_alert_escalation_calibrated_age_seconds gauge",
        "yichen_alert_escalation_calibrated_age_seconds {}".format(
            "NaN" if not SKEW_AT else "{:.3f}".format(time.time() - SKEW_AT)),
    ]
    return "\n".join(lines) + "\n"


def render_status():
    rows, stats = snapshot()
    items = [{
        "alertname": v["alertname"],
        "instance": v["instance"],
        "ageSeconds": round(v["age"], 1),
        "ageBasis": v.get("why", ""),
        "level": v["level"],
        "escalatedAt": v["escalated"],
        "escalatedAgeSeconds": round(v.get("escalatedAge", 0.0), 1),
        "level2At": v.get("level2", 0.0),
        "absentPolls": v["absent"],
    } for v in rows.values()]
    items.sort(key=lambda x: -x["ageSeconds"])
    silenced_items = [{
        "alertname": v["alertname"],
        "instance": v["instance"],
        "seconds": round(v.get("seconds", 0.0), 1),
        "silencedBy": list(v.get("silenceIds") or []),
        "absentPolls": v.get("absent", 0),
    } for v in snapshot_silenced().values()]
    silenced_items.sort(key=lambda x: -x["seconds"])
    return json.dumps({
        "ok": True,
        "pid": os.getpid(),
        "silencedTracked": len(silenced_items),
        "silencedSeen": stats["silencedSeen"],
        "silencedRestored": SILENCED_RESTORED,
        "blindSilence": bool(ARGS.blind_silence),
        "silencedItems": silenced_items,
        "am": ARGS.am,
        "to": ARGS.to,
        "afterSeconds": ARGS.after,
        "after2Seconds": ARGS.after2,
        "blindLevel2": bool(ARGS.blind_level2),
        "prom": ARGS.prom,
        "skew": None if SKEW_REAL is None else round(SKEW_REAL, 3),
        "skewUsed": None if judge_skew()[0] is None else round(judge_skew()[0], 3),
        "skewBasis": judge_skew()[1],
        "skewSlack": ARGS.skew_slack,
        "calibrateAge": None if not SKEW_AT else round(time.time() - SKEW_AT, 1),
        "calibrateErr": SKEW_ERR,
        "blindCalibrate": bool(ARGS.blind_calibrate),
        "forRules": len(FOR_TABLE),
        "forUnknown": stats["forUnknown"],
        "rulesAge": None if not FOR_AT else round(time.time() - FOR_AT, 1),
        "rulesErr": FOR_ERR,
        "blindFor": bool(ARGS.blind_for),
        "intervalSeconds": ARGS.interval,
        "polledAt": stats["lastPollAt"],
        "oldestSeconds": round(stats["oldest"], 1),
        "tracked": len(rows),
        "sent": stats["sent"],
        "sent2": stats["sent2"],
        "stateFile": ARGS.state_file,
        "stateRestored": STATE_LOADED,
        "stateEntries": STATE_SAVED,
        "stateSavedAge": None if not STATE_AT else round(time.time() - STATE_AT, 1),
        "stateErr": STATE_ERR,
        "blindState": bool(ARGS.blind_state),
        "items": items,
    }, ensure_ascii=False)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if path == "/metrics":
            self._send(200, render_metrics(), "text/plain; version=0.0.4; charset=utf-8")
        elif path == "/status":
            self._send(200, render_status())
        elif path == "/health":
            _rows, stats = snapshot()
            if stats["lastPollOk"] == 1:
                self._send(200, json.dumps({"ok": True}))
            else:
                self._send(503, json.dumps({"ok": False, "reason": "最近一轮读 AM 失败"}))
        else:
            self._send(404, json.dumps({"ok": False, "reason": "未知路径 {}".format(path)}))


def loop():
    log("开始轮询：AM={}，阈值 {} 秒，每 {} 秒一次，升级发往 {}".format(
        ARGS.am, ARGS.after, ARGS.interval, ARGS.to))
    log("判据在减两台机器的钟：校准源 {}，每 {:.0f} 秒一次，超过 {:.0f} 秒没更新"
        "按不知道算（上界 +{:.0f} 秒）{}".format(
            ARGS.prom, ARGS.calibrate_interval, ARGS.calibrate_stale, ARGS.skew_slack,
            "；--blind-calibrate 生效，本次不校准" if ARGS.blind_calibrate else ""))
    log("起算点要加规则的 for（startsAt 是 for 满足的时刻，不是故障开始）："
        "规则表每 {:.0f} 秒刷新一次{}".format(
            ARGS.rules_interval,
            "；--blind-for 生效，本轮不加" if ARGS.blind_for else ""))
    if ARGS.after2 > ARGS.after and not ARGS.blind_level2:
        log("阶梯：{:.0f} 秒喊第一级，{:.0f} 秒喊第二级（二次升级，另一句话）".format(
            ARGS.after, ARGS.after2))
    else:
        log("阶梯：只喊一级（{}）".format(
            "--blind-level2 生效" if ARGS.blind_level2
            else "--after2 没配或不递增，{:.0f} 秒以上只喊一次".format(ARGS.after)))
    if not ARGS.state_file:
        log("升级记账只存内存（没配 --state-file）：重启之后喊过的会被再喊一遍")
    elif ARGS.blind_state:
        log("--blind-state 生效：本次不读也不写 {}，重启会重喊".format(ARGS.state_file))
    else:
        log("升级记账落盘到 {}（超过 {:.0f} 秒没更新的整份不读）".format(
            ARGS.state_file, ARGS.state_ttl))
    while not STOP.is_set():
        poll_once()
        STOP.wait(ARGS.interval)


def main():
    global ARGS, SKEW, SKEW_REAL, SKEW_AT
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9103)
    parser.add_argument("--am", default=os.environ.get("AM", "http://127.0.0.1:9093"))
    parser.add_argument("--to", default="http://127.0.0.1:9100/alert?channel=dingtalk")
    parser.add_argument("--after", type=float, default=600.0,
                        help="持续多少秒还没恢复就升级（默认 600）")
    parser.add_argument("--after2", type=float, default=0.0,
                        help="第二级的门槛（秒）：过了它再喊一次，文案是「二次升级」；"
                             "0 或 <= --after 当没配")
    parser.add_argument("--interval", type=float, default=15.0)
    parser.add_argument("--idle-clear", type=int, default=3,
                        help="连续几轮没见到就当它恢复了（默认 3）")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--prom", default=os.environ.get("PROM", "http://127.0.0.1:9090"),
                        help="校准源：startsAt 是它打的，判据要减两台机器的钟差")
    parser.add_argument("--calibrate-interval", type=float, default=60.0,
                        help="多久量一次钟差（默认 60 秒）")
    parser.add_argument("--calibrate-stale", type=float, default=300.0,
                        help="校准值多久没更新就按\"不知道\"算（默认 300 秒）")
    parser.add_argument("--skew-slack", type=float, default=5.0,
                        help="两台机器最长差多少秒；不知道时按它取上界，宁可早喊")
    parser.add_argument("--rules-interval", type=float, default=60.0,
                        help="多久刷新一次规则表（for 时长，默认 60 秒）")
    parser.add_argument("--blind-for", action="store_true",
                        help="反证：不加规则的 for，回到把 startsAt 当故障开始的行为")
    parser.add_argument("--blind-level2", action="store_true",
                        help="反证：不设第二级，回到「升一次就完」")
    parser.add_argument("--state-file", default="",
                        help="升级记账落盘到哪个文件（空 = 只存内存，重启就会重喊）")
    parser.add_argument("--state-ttl", type=float, default=86400.0,
                        help="状态文件超过多少秒算太老、整份不读（默认 86400）")
    parser.add_argument("--blind-state", action="store_true",
                        help="反证：不读不写状态文件，回到「重启就把喊过的再喊一遍」")
    parser.add_argument("--blind-silence", action="store_true",
                        help="反证：不记静默账，升级文案回到「看不出这条被静默过」的样子")
    parser.add_argument("--blind-calibrate", action="store_true",
                        help="反证：不校准，看它会不会照旧自信地判")
    parser.add_argument("--inject-skew", type=float, default=None,
                        help="反证：判据按这个钟差算（真实校准不参与，SKEW_REAL 不变）")
    ARGS = parser.parse_args()

    # 先读账再开始轮询：否则第一轮的空表会把上一轮"已经喊过"的覆盖掉
    load_state()

    if ARGS.inject_skew is not None:
        # 反证用：判据按注入值算，SKEW_REAL 也一起给（否则会走进"从未校准"分支）
        SKEW = SKEW_REAL = ARGS.inject_skew
        SKEW_AT = time.time()
        log("钟差被 --inject-skew 固定成 {:+.3f} 秒（反证用，不访问校准源）".format(
            ARGS.inject_skew))
    elif not ARGS.blind_calibrate:
        threading.Thread(target=calibrate_loop, daemon=True).start()

    if not ARGS.blind_for:
        threading.Thread(target=rules_loop, daemon=True).start()

    server = ThreadingHTTPServer(("0.0.0.0", ARGS.port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log("监听 0.0.0.0:{}（/metrics /status /health）".format(ARGS.port))

    def stop(_signum, _frame):
        log("收到退出信号")
        STOP.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    loop()
    save_state()
    server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
