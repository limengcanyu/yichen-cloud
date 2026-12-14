#!/usr/bin/env python3
"""暂停能被看见：主动查单的门闩状态做成指标，配"暂停超过 10 分钟"的告警。

门闩（第七十二轮）是手工动作：验证脚本要独占游标、排查时临时停手。风险是**暂停之后忘了恢复**——
主动查单停摆不像报错那么显眼，丢的是"渠道回调没到、靠主动查能补回来"的单，
订单会一直停在 PENDING_PAYMENT 等超时关单。所以这两个数要能被 Prometheus 看见。

脚本验的是链路，不是"代码里写了 Gauge"：

    A 开跑前没被别人暂停着（否则后面的断言分不清是谁置的）
    B 暂停后 actuator 里 paused=1，skipped_rounds 指标可读
    C Prometheus 抓到同一个 1（抓取链路没断）
    D 规则 YichenQueryJobPaused 已加载且 health=ok
    E 此刻还没触发告警（for: 10m 真的在等，不是一暂停就报）
    F 恢复后 actuator 回到 0，Prometheus 也跟着回落
    H 暂停 12 秒后 pause_seconds 也是 12 上下（0/1 之外还能看到"停了多久"）
    I 恢复后 pause_seconds 归零，last_pause_seconds 留下这次的时长
    J 升级规则 YichenQueryJobPausedLong 已加载（暂停超过 1 小时报 critical）
    G 收尾时门闩是恢复状态（别把服务留在暂停里）

用法：python3 scripts/verify-query-job-gate-metrics.py
前置：全栈已起，payment 已构建到带 /internal/payments/query/job 与门闩指标的版本
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request

PAYMENT = os.environ.get("PAYMENT_URL", "http://127.0.0.1:8205")
PROM = os.environ.get("PROM_URL", "http://127.0.0.1:9090")
INTERNAL_KEY = "yichen-internal-dev-key"

JOB_URL = PAYMENT + "/internal/payments/query/job"
PAUSED_METRIC = "yichen_payment_query_job_paused"
SKIPPED_METRIC = "yichen_payment_query_job_skipped_rounds"
ALERT = "YichenQueryJobPaused"
ALERT_LONG = "YichenQueryJobPausedLong"

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def get(url, timeout=15, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode()
    except Exception as ex:  # noqa: BLE001
        print("    请求失败 {}: {}".format(url, ex))
        return None


def post(url):
    req = urllib.request.Request(url, data=b"", method="POST", headers={"X-Internal-Key": INTERNAL_KEY})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read().decode())
    except Exception as ex:  # noqa: BLE001
        print("    请求失败 {}: {}".format(url, ex))
        return None


def job(action=""):
    url = JOB_URL + ("/" + action if action else "")
    if action:
        body = post(url)
        return (body or {}).get("data") or {}
    text = get(url, headers={"X-Internal-Key": INTERNAL_KEY})
    if not text:
        return {}
    try:
        return (json.loads(text) or {}).get("data") or {}
    except ValueError:
        return {}


def metric(name):
    """从 /actuator/prometheus 文本里取指标值（忽略标签，取第一行）"""
    body = get(PAYMENT + "/actuator/prometheus")
    if not body:
        return None
    for line in body.splitlines():
        if line.startswith(name + "{") or line.startswith(name + " "):
            try:
                return float(line.rsplit(" ", 1)[1])
            except ValueError:
                return None
    return None


def prom_query(expr):
    body = get(PROM + "/api/v1/query?query=" + urllib.parse.quote(expr))
    if not body:
        return None
    try:
        data = json.loads(body)["data"]["result"]
    except Exception:  # noqa: BLE001
        return None
    if not data:
        return None
    try:
        return float(data[0]["value"][1])
    except Exception:  # noqa: BLE001
        return None


def wait_value(reader, predicate, seconds, label):
    deadline = time.time() + seconds
    last = None
    while time.time() < deadline:
        last = reader()
        if last is not None and predicate(last):
            return last
        time.sleep(5)
    print("    {} 超时，最后一次读到 {}".format(label, last))
    return last


def rule_health(name=ALERT):
    body = get(PROM + "/api/v1/rules")
    if not body:
        return None
    try:
        groups = json.loads(body)["data"]["groups"]
    except Exception:  # noqa: BLE001
        return None
    for group in groups:
        for rule in group.get("rules", []):
            if rule.get("name") == name:
                return rule.get("health")
    return "missing"


def active_alerts():
    body = get(PROM + "/api/v1/alerts")
    if not body:
        return None
    try:
        alerts = json.loads(body)["data"]["alerts"]
    except Exception:  # noqa: BLE001
        return None
    # /api/v1/alerts 里 pending 也在：for: 10m 没到之前它是 pending，不是 firing。
    # 这里只认 firing——"暂停几十秒就开始报"才是要防的误报
    names = (ALERT, ALERT_LONG)
    return [
        a for a in alerts if a.get("labels", {}).get("alertname") in names and a.get("state") == "firing"
    ]


def main():
    print("[A] 开跑前门闩状态")
    before = job()
    if before.get("paused") is False:
        ok("A 开跑前没被暂停", "paused=false running={}".format(before.get("running")))
    else:
        # 被别人暂停着：先恢复，否则 F 项分不清是谁置的
        job("resume")
        again = job()
        if again.get("paused") is False:
            ok("A 开跑前没被暂停", "原本是暂停状态，已恢复（paused 现在是 false）")
        else:
            bad("A 开跑前没被暂停", "恢复后仍是 paused={}".format(again.get("paused")))
            return finish()

    print("[B] 暂停")
    paused = job("pause")
    actuator_paused = wait_value(lambda: metric(PAUSED_METRIC), lambda v: v == 1.0, 30, "actuator paused")
    skipped = metric(SKIPPED_METRIC)
    if paused.get("paused") is True and actuator_paused == 1.0:
        ok(
            "B 暂停后指标为 1",
            "接口 paused={} running={}，actuator {}={}，{}={}".format(
                paused.get("paused"), paused.get("running"), PAUSED_METRIC, actuator_paused, SKIPPED_METRIC, skipped
            ),
        )
    else:
        bad("B 暂停后指标为 1", "接口 {}，actuator={}".format(paused, actuator_paused))
    if skipped is None:
        bad("B skipped_rounds 指标可读", "actuator 里找不到 {}".format(SKIPPED_METRIC))

    print("[C] Prometheus 抓取")
    prom_paused = wait_value(lambda: prom_query("max by (application) ({})".format(PAUSED_METRIC)), lambda v: v == 1.0, 90,
                             "prometheus paused")
    if prom_paused == 1.0:
        ok("C Prometheus 抓到 paused=1", "max by (application) = 1")
    else:
        bad("C Prometheus 抓到 paused=1", "读到 {}".format(prom_paused))

    print("[D] 规则加载")
    health = rule_health()
    if health == "ok":
        ok("D 规则 YichenQueryJobPaused health=ok", "规则文件能被 Prometheus 正确解析")
    else:
        bad("D 规则 YichenQueryJobPaused health=ok", "health={}".format(health))

    print("[E] 还没触发告警")
    alerts = active_alerts()
    if alerts is not None and len(alerts) == 0:
        ok("E 才暂停几十秒，告警不应触发", "for: 10m 还没到，最多是 pending")
    else:
        bad("E 才暂停几十秒，告警不应触发", "已经 firing {} 条".format(len(alerts or [])))

    print("[F] 恢复")
    job("resume")
    actuator_back = wait_value(lambda: metric(PAUSED_METRIC), lambda v: v == 0.0, 30, "actuator 回落")
    prom_back = wait_value(lambda: prom_query("max by (application) ({})".format(PAUSED_METRIC)), lambda v: v == 0.0, 90,
                           "prometheus 回落")
    if actuator_back == 0.0 and prom_back == 0.0:
        ok("F 恢复后两边都回到 0", "actuator=0，Prometheus=0")
    else:
        bad("F 恢复后两边都回到 0", "actuator={} Prometheus={}".format(actuator_back, prom_back))

    print("[H] 暂停 12 秒：pause_seconds 应该也在 12 上下")
    job("pause")
    time.sleep(12)
    pause_seconds = metric("yichen_payment_query_job_pause_seconds")
    pause_count = metric("yichen_payment_query_job_pause_count")
    if pause_seconds is not None and 8 <= pause_seconds <= 40:
        ok(
            "H 暂停时长在涨",
            "pause_seconds={}（12 秒后再抓，允许抓取/时钟误差），已暂停 {} 次".format(pause_seconds, pause_count),
        )
    else:
        bad("H 暂停时长在涨", "pause_seconds={}，期望 8~40".format(pause_seconds))

    print("[I] 恢复：当前值归零，上次停多久留下来")
    job("resume")
    current_back = wait_value(lambda: metric("yichen_payment_query_job_pause_seconds"), lambda v: v == 0.0, 30,
                              "pause_seconds 归零")
    last = metric("yichen_payment_query_job_last_pause_seconds")
    if current_back == 0.0 and last is not None and last >= 8:
        ok("I 恢复后归零、保留上次时长", "pause_seconds=0，last_pause_seconds={}".format(last))
    else:
        bad("I 恢复后归零、保留上次时长", "pause_seconds={} last_pause_seconds={}".format(current_back, last))

    print("[J] 升级规则（暂停超过 1 小时报 critical）")
    long_health = rule_health(ALERT_LONG)
    if long_health == "ok":
        ok("J 规则 YichenQueryJobPausedLong health=ok", "10 分钟 warning、1 小时 critical 两层都在")
    else:
        bad("J 规则 YichenQueryJobPausedLong health=ok", "health={}".format(long_health))

    return finish()


def finish():
    state = job()
    if state.get("paused") is False:
        ok("G 收尾时门闩是恢复状态", "paused=false skippedRounds={}".format(state.get("skippedRounds")))
    else:
        bad("G 收尾时门闩是恢复状态", "paused={}（服务被留在暂停里，手工 resume）".format(state.get("paused")))

    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())