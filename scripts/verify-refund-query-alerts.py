#!/usr/bin/env python3
"""退款自动查单自己坏掉时，得有人被叫醒。

第八十五轮给了 `UNKNOWN` 一条自动出口（查单），第八十六轮补它的失效信号。
三种"看起来正常"的停摆：

1. 开关被关掉 —— 任务不在了，`runs_total` 就是一条不动的直线；
2. 开着但一轮都没跑 —— 线程池没起、任务被摘掉；
3. 跑得出错 —— 查单抛异常、金额对不上。

前两种靠 `yichen_payment_refund_query_enabled` + `yichen_payment_refund_query_runs_total`，
第三种靠 `yichen_payment_refund_query_total{result=...}`。

`promtool test rules` 只证明"表达式算得对"。这个脚本走真链路：

    0 前置：清掉上一轮的证据，确认金额不一致告警此刻不在 firing
      （规则看的是 increase(...[15m])。只清一边不行：只重启 payment，Prometheus 里
        旧增量还在窗口里；只重启 Prometheus，新 TSDB 的第一条样本就是 4，
        increase 会把它当成一次增量。两边都得从头开始）
    A 四条规则真的被 Prometheus 加载了（health=ok）
    A2 规则表达式里引用的 yichen_* 指标，Prometheus 里真的存在
    B 开关指标=1、runs_total 因手工跑一轮而增长
    C 造一笔金额不一致（渠道记 9.99、退款单 399.00），查单会按「宁可不动」跳过
    D YichenRefundQueryAmountMismatch 在 Prometheus 里真的进入 firing，标签带 application/severity
    E 同一时刻 YichenRefundQueryError 不许被误触发（金额不一致不是异常）
    F 同一时刻 YichenRefundQueryStalled 不许被误触发（刚跑过）
    G 收尾：删掉造的数据

用法：
    python3 scripts/verify-refund-query-alerts.py
"""

import json
import os
from datetime import datetime
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PAYMENT = os.environ.get("PAYMENT_URL", "http://127.0.0.1:8205")
PROM = os.environ.get("PROM_URL", "http://127.0.0.1:9090")
COMPOSE = ("docker", "compose", "-f", "deploy/docker-compose.yml")
INTERNAL_KEY = "yichen-internal-dev-key"
PREFIX = "RQA-"
BASE_ID = 915000000000000000
APPLICATION = "yichen-payment-service"
EXPECTED_RULES = (
    "YichenRefundQueryEnabledOff",
    "YichenRefundQueryStalled",
    "YichenRefundQueryAmountMismatch",
    "YichenRefundQueryError",
)
FIRE_WAIT_SECONDS = 180

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


def http(method, url, body=None, headers=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as ex:
        try:
            return ex.code, json.loads(ex.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            return ex.code, {}
    except Exception:  # noqa: BLE001
        return 0, {}


def internal(method, path, timeout=120):
    return http(method, PAYMENT + path, headers={"X-Internal-Key": INTERNAL_KEY}, timeout=timeout)


def sql(statement):
    r = subprocess.run(
        [
            *COMPOSE,
            "exec",
            "-T",
            "mysql",
            "mysql",
            "--default-character-set=utf8mb4",
            "-uroot",
            "-pyichen123456",
            "-N",
            "-B",
            "yichen_payment",
            "-e",
            statement,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def prom_query(expr):
    q = urllib.parse.urlencode({"query": expr})
    st, body = http("GET", PROM + "/api/v1/query?" + q, timeout=30)
    if st != 200:
        return None
    result = (body.get("data") or {}).get("result") or []
    if not result:
        return None
    return float(result[0]["value"][1])


def wait_value(expr, predicate, timeout=90):
    """重启后第一条样本要等一次 scrape；读不到不等于 0"""
    deadline = time.time() + timeout
    value = None
    while time.time() < deadline:
        value = prom_query(expr)
        if value is not None and predicate(value):
            return value
        time.sleep(3)
    return value


def firing_names():
    st, body = http("GET", PROM + "/api/v1/alerts", timeout=30)
    if st != 200:
        return None
    alerts = (body.get("data") or {}).get("alerts") or []
    return {a["labels"].get("alertname"): a for a in alerts if a.get("state") == "firing"}


def wait_firing(alertname, timeout=FIRE_WAIT_SECONDS):
    deadline = time.time() + timeout
    while time.time() < deadline:
        alerts = firing_names()
        if alerts and alertname in alerts:
            return alerts[alertname]
        time.sleep(5)
    return None


def cleanup():
    sql("DELETE FROM t_refund WHERE refund_no LIKE '{}%';".format(PREFIX))


def seed():
    """一笔 UNKNOWN，悬了 8 分钟（越过 min-age=5），渠道那边记着 9.99 —— 与退款单的 399.00 不一致"""
    cleanup()
    sql(
        "INSERT INTO t_refund (id, refund_no, order_no, payment_no, amount, status, reason,"
        " attempts, fail_reason, refund_time, executing_until, create_time, update_time, deleted, version)"
        " VALUES ({}, '{}-1', 'OD-{}-1', 'PAY-{}-1', 399.00, 'UNKNOWN', '验证查单告警', 1,"
        " '渠道超时 5000 毫秒', NULL, NULL, NOW() - INTERVAL 9 MINUTE, NOW() - INTERVAL 8 MINUTE, 0, 0);"
        .format(BASE_ID + 1, PREFIX, PREFIX, PREFIX)
    )


def seed_channel_mismatch():
    st, body = internal("POST", "/internal/mock-channel/refund-trades/{}-1?amount=9.99&success=true".format(PREFIX))
    if st != 200:
        raise RuntimeError("渠道结论注入失败 status={} body={}".format(st, body))


def compose_restart(service, timeout=180):
    r = subprocess.run(
        [*COMPOSE, "restart", service], capture_output=True, text=True, timeout=timeout
    )
    if r.returncode != 0:
        raise RuntimeError("重启 {} 失败: {}".format(service, r.stderr.strip()))


def wait_healthy(container, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Health.Status}}", container],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if r.stdout.strip() == "healthy":
            time.sleep(3)
            return True
        time.sleep(3)
    return False


def wait_rules_ok(timeout=120):
    """刚起来时 health 是 unknown，要等第一轮评估完成"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        loaded = rules_loaded() or {}
        if len(loaded) == len(EXPECTED_RULES) and all(v[1] == "ok" for v in loaded.values()):
            return loaded
        time.sleep(3)
    return rules_loaded() or {}


def prom_start_time():
    st, body = http("GET", PROM + "/api/v1/status/runtimeinfo", timeout=10)
    if st != 200:
        return None
    raw = (body.get("data") or {}).get("startTime")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def reset_prometheus():
    """service 侧计数器归零 + TSDB 清空，两边都从头开始"""
    compose_restart("payment-service")
    if not wait_healthy("yichen-cloud-payment-service-1"):
        raise RuntimeError("payment 180 秒没到 healthy")
    marked = time.time()
    compose_restart("prometheus")
    # 只看 /-/ready 不够：旧进程还没退干净时它照样回 200，读到的还是旧 TSDB。
    # 认 startTime 才行——那是这份 TSDB 的出生时间。
    deadline = time.time() + 120
    while time.time() < deadline:
        started = prom_start_time()
        if started is not None and started >= marked - 2:
            time.sleep(2)
            return True
        time.sleep(2)
    return False


def wait_series_ready(timeout=180):
    """只等"必须存在"的两条核心序列。

    这里刻意不读 rules.yml：如果规则里把指标名写错了，用"文件里写的东西全在"
    当就绪条件会永远等不到，故障注入时就分不清是"服务没起来"还是"规则写错了"。
    """
    core = {"yichen_payment_refund_query_enabled", "yichen_payment_refund_query_total"}
    deadline = time.time() + timeout
    while time.time() < deadline:
        live = live_metric_names() or set()
        if core <= live:
            return True
        time.sleep(3)
    return False


def rules_loaded():
    st, body = http("GET", PROM + "/api/v1/rules", timeout=30)
    if st != 200:
        return None
    found = {}
    for group in (body.get("data") or {}).get("groups") or []:
        for rule in group.get("rules") or []:
            if rule.get("name") in EXPECTED_RULES:
                found[rule["name"]] = (group.get("name"), rule.get("health"))
    return found


def rule_metric_names():
    """rules.yml 表达式里出现的 yichen_* 指标名（注释与 annotation 文本不算）"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "deploy", "prometheus", "rules.yml")
    names = set()
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if stripped.startswith("#") or "description:" in line or "summary:" in line:
                continue
            names.update(re.findall(r"yichen_[a-z0-9_]+", line))
    return names


def live_metric_names():
    st, body = http("GET", PROM + "/api/v1/label/__name__/values", timeout=30)
    if st != 200:
        return None
    return set((body.get("data") or []))


def main():
    print("[0] 前置：计数器与评估历史一起归零，告警不在 firing")
    try:
        reset_prometheus()
    except RuntimeError as exc:
        bad("0 前置复位", str(exc))
        return finish()
    if not wait_series_ready():
        bad("0 指标已抓齐", "180 秒内仍缺 rules.yml 引用的指标")
    else:
        ok("0 指标已抓齐", "rules.yml 引用的指标重新出现在 TSDB 里")
    deadline = time.time() + 90
    leftover = None
    while time.time() < deadline:
        alerts = firing_names() or {}
        leftover = alerts.get("YichenRefundQueryAmountMismatch")
        if leftover is None:
            break
        time.sleep(5)
    if leftover is None:
        ok("0 告警已清空", "金额不一致告警不在 firing，D 组看到的一定是本次造出来的")
    else:
        bad(
            "0 告警已清空",
            "重启后这条告警还在 firing（activeAt={}）—— TSDB 没清掉，D 组可能是旧告警".format(
                leftover.get("activeAt")
            ),
        )

    print("\n[A] 四条规则真的被 Prometheus 加载了")
    loaded = wait_rules_ok()
    if loaded is None:
        bad("A 规则已加载", "读不到 /api/v1/rules")
        return finish()
    missing = [name for name in EXPECTED_RULES if name not in loaded]
    broken = {name: value for name, value in loaded.items() if value[1] != "ok"}
    if missing or broken:
        bad("A 规则已加载", "缺 {} 异常 {}".format(missing, broken))
    elif all(value[0] == "yichen-refund-query" for value in loaded.values()):
        ok("A 规则已加载", "4 条都在 yichen-refund-query 组，health=ok")
    else:
        bad("A 规则已加载", "分组不对：{}".format(loaded))

    try:
        print("\n[A2] 规则引用的指标，Prometheus 里真的存在")
        declared = rule_metric_names()
        live = live_metric_names()
        if live is None:
            bad("A2 指标名都存在", "读不到 /api/v1/label/__name__/values")
        else:
            missing = sorted(name for name in declared if name not in live)
            if missing:
                bad(
                    "A2 指标名都存在",
                    "规则引用了不存在的指标 {}（这种规则永远不会触发，promtool 测不出来）".format(missing),
                )
            else:
                ok("A2 指标名都存在", "rules.yml 引用的 {} 个 yichen_* 指标全在".format(len(declared)))

        print("\n[B] 开关指标与 runs 指标都在动")
        enabled = wait_value(
            'yichen_payment_refund_query_enabled{{application="{}"}}'.format(APPLICATION),
            lambda v: abs(v - 1) < 0.001,
        )
        if enabled is not None and abs(enabled - 1) < 0.001:
            ok("B 开关指标=1", "yichen_payment_refund_query_enabled=1")
        else:
            bad("B 开关指标=1", "读到 {}".format(enabled))

        runs_expr = 'sum(yichen_payment_refund_query_total{{application="{}",result="runs"}})'.format(APPLICATION)
        # 计数器在构造时就注册了，但重启后要等一次 scrape 才读得到
        before = wait_value(runs_expr, lambda v: True)
        st, body = internal("POST", "/internal/refunds/query/run")
        if st != 200:
            bad("B 手工跑一轮", "HTTP {} body={}".format(st, body))
            return finish()
        # 计数器要等一次 scrape（15 秒），跑完立刻读读到的是上一轮
        deadline = time.time() + 60
        after = before
        while time.time() < deadline:
            after = prom_query(runs_expr)
            if after is not None and before is not None and after > before:
                break
            time.sleep(5)
        if after is not None and before is not None and after > before:
            ok("B runs 在涨", "{} -> {}".format(int(before), int(after)))
        else:
            bad("B runs 在涨", "{} -> {}".format(before, after))

        print("\n[C] 造一笔金额不一致：渠道记 9.99，退款单 399.00")
        seed()
        seed_channel_mismatch()
        st, body = internal("POST", "/internal/refunds/query/run")
        if st != 200:
            bad("C 造场景", "HTTP {} body={}".format(st, body))
            return finish()
        row = sql("SELECT status, IFNULL(fail_reason, '-') FROM t_refund WHERE refund_no='{}-1';".format(PREFIX))
        if row.split("\t")[0] == "UNKNOWN":
            ok("C 查单按「宁可不动」跳过", "状态仍是 UNKNOWN，说明={}".format(row.split("\t")[1][:40]))
        else:
            bad("C 查单按「宁可不动」跳过", "行={}".format(row))

        print("\n[D] 金额不一致必须在 Prometheus 里真的 firing")
        alert = wait_firing("YichenRefundQueryAmountMismatch")
        if alert is None:
            bad("D 告警真的 firing", "{} 秒内没在 /api/v1/alerts 里看到 firing".format(FIRE_WAIT_SECONDS))
        else:
            labels = alert.get("labels") or {}
            if labels.get("severity") == "critical" and labels.get("application") == APPLICATION:
                ok(
                    "D 告警真的 firing",
                    "severity=critical application={} 值={}".format(
                        labels.get("application"), alert.get("value")
                    ),
                )
            else:
                bad("D 告警真的 firing", "标签不对 {}".format(labels))

        print("\n[E] 金额不一致不许被算成「查单异常」")
        alerts = firing_names() or {}
        if "YichenRefundQueryError" in alerts:
            bad("E 没误报查单异常", "YichenRefundQueryError 也 firing 了 —— 两个 tag 混了")
        else:
            ok("E 没误报查单异常", "error 计数仍是 0/未触发")

        print("\n[F] 刚跑过一轮，不许报「停摆」")
        if "YichenRefundQueryStalled" in alerts:
            bad("F 没误报停摆", "YichenRefundQueryStalled 也 firing 了 —— 停摆判定被一次运行满足")
        else:
            ok("F 没误报停摆", "runs 在涨，停摆规则保持沉默")
    finally:
        print("\n[G] 收尾：删掉造的数据")
        cleanup()
        left = sql("SELECT COUNT(*) FROM t_refund WHERE refund_no LIKE '{}%';".format(PREFIX))
        if left == "0":
            ok("G 自造的数据清干净", "t_refund 无残留")
        else:
            bad("G 自造的数据清干净", "还剩 {} 笔".format(left))
    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print("::error::脚本异常: {}".format(exc))
        raise
