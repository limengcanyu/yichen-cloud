#!/usr/bin/env python3
"""校验「调度停摆」这条告警不是对着一条已经死掉的序列喊话。

promtool 只证明算术对，不管指标在不在——第八十六轮就吃过这个亏：把规则里的指标名
写成不存在的 `yichen_payment_refund_query_runs_total`，promtool 照样全绿。
这个脚本补另一半：

A 两条规则真的被 Prometheus 加载了（文件里有 ≠ 进程里有）；
B 对账计数器在 30 分钟窗口里确实涨过（正侧是活的，不是一条永远为 0 的死序列）；
C 规则窗口和对账节拍匹配：30 分钟至少容得下 3 轮，否则一次正常抖动就会误报；
D 回补积压指标存在且当前为 0（反误报的基线）；
E 组里引用的指标名在线上真实存在（改名后规则会静默失明，promtool 不会拦）。

用法：
    python3 scripts/verify-scheduler-alerts.py

负向验证：把规则拷到 /tmp 改坏一个指标名，再 RULES=/tmp/rules.yml 跑一次，E 会红。
"""

import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request

PROMETHEUS = os.environ.get("PROMETHEUS", "http://127.0.0.1:9090")
RULES = os.environ.get("RULES", "deploy/prometheus/rules.yml")
GROUP = "yichen-scheduler-liveness"
CONTAINER = os.environ.get("INVENTORY_CONTAINER", "yichen-cloud-inventory-service-1")

# PromQL 函数与关键字：抽指标名时要先剔掉，否则 "sum" 也会被当成指标
NON_METRICS = {
    "sum", "rate", "increase", "max", "min", "avg", "count", "by", "without", "on",
    "ignoring", "group_left", "group_right", "unless", "and", "or", "offset", "bool",
    "absent", "irate", "histogram_quantile", "topk", "bottomk", "vector", "time",
    "label_replace", "delta", "idelta", "avg_over_time", "max_over_time",
}

WINDOW_SECONDS = 30 * 60
MIN_RUNS_IN_WINDOW = 3


def get_json(path, params=None):
    url = PROMETHEUS + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def query(expr):
    data = get_json("/api/v1/query", {"query": expr})
    if data.get("status") != "success":
        raise RuntimeError("查询失败: " + expr)
    return data["data"]["result"]


def load_group():
    import yaml

    with open(RULES, encoding="utf-8") as fp:
        doc = yaml.safe_load(fp)
    for group in doc["groups"]:
        if group["name"] == GROUP:
            return {rule["alert"]: rule["expr"] for rule in group["rules"]}
    return {}


def metric_names(expr, labels):
    """从表达式里抽指标名：去掉标签值、函数关键字、label 名，剩下的就是指标"""
    stripped = re.sub(r'"[^"]*"', " ", expr)
    identifiers = set(re.findall(r"\b[a-zA-Z_:][a-zA-Z0-9_:]*\b", stripped))
    return {i for i in identifiers if i not in NON_METRICS and i not in labels}


def interval_seconds():
    """从容器声明里读对账节拍（Compose 注入的环境变量，不是进程里的 -D）"""
    try:
        out = subprocess.run(
            ["docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", CONTAINER],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as e:
        print(f"  （读不到容器 {CONTAINER} 的环境变量：{e}；退回默认 600s）")
        return 600
    for line in out.splitlines():
        if line.startswith("RECONCILE_INTERVAL="):
            raw = line.split("=", 1)[1].strip()
            match = re.fullmatch(r"(\d+)(s|m|h)?", raw)
            if not match:
                return 600
            scale = {"s": 1, "m": 60, "h": 3600, None: 1}[match.group(2)]
            return int(match.group(1)) * scale
    return 600


def main():
    problems = []
    alerts = load_group()
    if not alerts:
        print(f"✗ 规则文件里没有 {GROUP} 组（{RULES}）")
        return 1
    print(f"规则组 {GROUP}：{', '.join(alerts)}")

    # A. 文件里有之外，还得确认 Prometheus 进程里加载了
    try:
        loaded = set()
        for group in get_json("/api/v1/rules")["data"]["groups"]:
            if group["name"] == GROUP:
                loaded = {rule["name"] for rule in group["rules"]}
        missing = sorted(set(alerts) - loaded)
        if missing:
            problems.append(f"A 规则未被加载：{missing}（改完文件要 kill -HUP prometheus）")
        else:
            print(f"✓ A {len(loaded)} 条规则已加载")
    except Exception as e:  # noqa: BLE001
        problems.append(f"A 读 /api/v1/rules 失败：{e}")

    # B. 对账计数器在 30 分钟窗口里必须涨过
    runs = query('increase(yichen_inventory_reconcile_runs_total{job="yichen-services"}[30m])')
    if not runs:
        problems.append(
            "B 对账计数器在 30 分钟内没有增长：要么任务真的没跑，要么栈刚起来还没到第一轮（默认 600s）"
        )
    else:
        total = sum(float(r["value"][1]) for r in runs)
        if total < 1:
            problems.append(f"B 对账 30 分钟内只涨了 {total:.2f} 轮，规则会一直为 0 而误报")
        else:
            print(f"✓ B 对账 30 分钟涨了 {total:.2f} 轮")

    # C. 窗口要容得下足够多轮：一颗轮次失败不该立刻变成告警
    interval = interval_seconds()
    runs_in_window = WINDOW_SECONDS / interval
    if runs_in_window < MIN_RUNS_IN_WINDOW:
        problems.append(
            f"C 规则窗口 30m 只容得下 {runs_in_window:.1f} 轮（节拍 {interval}s）："
            f"少于 {MIN_RUNS_IN_WINDOW} 轮，一次正常抖动就会误报，窗口要放大或节拍要调小"
        )
    else:
        print(f"✓ C 30m 窗口容得下 {runs_in_window:.0f} 轮（节拍 {interval}s）")

    # D. 积压指标存在且当前为 0
    pending = query('max by (application) (yichen_order_stock_release_pending)')
    if not pending:
        problems.append("D 找不到 yichen_order_stock_release_pending：积压告警会永远为假")
    else:
        value = max(float(r["value"][1]) for r in pending)
        if value > 0:
            problems.append(f"D 当前已有 {value:.0f} 笔取消订单等着回补库存，先确认是不是真卡住了")
        else:
            print("✓ D 回补积压指标存在，当前为 0")

    # E. 组里引用的指标名必须真实存在（promtool 不校验这一点）
    try:
        labels = set(get_json("/api/v1/labels")["data"])
        names = set(get_json("/api/v1/label/__name__/values")["data"])
        all_metrics = set()
        for expr in alerts.values():
            all_metrics |= metric_names(expr, labels)
        missing = sorted(all_metrics - names)
        if missing:
            problems.append(f"E 规则引用的指标在线上不存在：{missing}（改名后告警会静默失明）")
        else:
            print(f"✓ E 引用的 {len(all_metrics)} 个指标名都真实存在")
    except Exception as e:  # noqa: BLE001
        problems.append(f"E 核对指标名失败：{e}")

    print()
    if problems:
        for problem in problems:
            print("✗ " + problem)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
