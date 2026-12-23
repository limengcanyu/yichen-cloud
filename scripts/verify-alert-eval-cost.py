#!/usr/bin/env python3
"""量一遍「Prometheus 自己算这些规则要多久」——这是 127 那本账里没算进去的一段。

127 把"停服务到群里看到"拆成 scrape / for / group_wait 三段，加起来 ~100 秒。
但规则评估本身也要时间：如果某条 `expr` 写得贵（大范围 `count_over_time`、
对 `__name__=~".+"` 做聚合），它会把整个 group 卡住，而 group 是串行评估的——
于是"下一轮评估"被推迟，告警比账本上算的还要晚。

当前 6 组 19 条规则加起来只有几毫秒，相对于 `evaluation_interval: 15s` 可以忽略。
这个脚本就是把"可以忽略"变成一个有数字、有上限、会变红的断言。

五项：
  A 运行中的组数/规则数与 rules.yml 对得上（改完配置没 reload 会在这里露出来）
  B 每组评估耗时 ≤ 50ms
  C 最贵那一组的单条平均 ≤ 15ms
  D 六组之和 ≤ 100ms，且不超过 evaluation_interval 的 5%
  E /metrics 里的 `prometheus_rule_group_last_duration_seconds` 与 API 的 evaluationTime
    同量级（比值 0.1~10），且组名集合一致

用法：
    scripts/verify-alert-eval-cost.py
    scripts/verify-alert-eval-cost.py --prom http://127.0.0.1:9090
"""

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES_YML = ROOT / "deploy" / "prometheus" / "rules.yml"
PROM_YML = ROOT / "deploy" / "prometheus" / "prometheus.yml"

GROUP_BUDGET_MS = 50.0
RULE_AVG_BUDGET_MS = 15.0
TOTAL_BUDGET_MS = 100.0
INTERVAL_SHARE = 0.05

FAILS = []


def say(tag, ok, text):
    mark = "OK  " if ok else "FAIL"
    print(f"  [{mark}] {tag} {text}")
    if not ok:
        FAILS.append(f"{tag} {text}")


def fetch(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read().decode("utf-8")


def api_groups(prom):
    data = json.loads(fetch(prom + "/api/v1/rules?type=alert"))["data"]
    out = []
    for g in data["groups"]:
        out.append({
            "name": g["name"],
            "rules": len(g["rules"]),
            "ms": float(g["evaluationTime"]) * 1000.0,
        })
    return out


def metrics_groups(prom):
    """/metrics 里的 last_duration，按 rule_group 的 `<file>;<group>` 拆出组名。"""
    text = fetch(prom + "/metrics")
    out = {}
    pat = re.compile(r'^prometheus_rule_group_last_duration_seconds\{rule_group="([^"]+)"\}\s+(\S+)$',
                     re.M)
    for raw, value in pat.findall(text):
        name = raw.split(";")[-1]
        out[name] = float(value) * 1000.0
    return out


def conf_groups():
    """rules.yml 里的 group 名与规则数。"""
    text = RULES_YML.read_text(encoding="utf-8")
    groups, cur, count = {}, None, 0
    for line in text.splitlines():
        s = line.strip()
        m = re.match(r"^-\s*name:\s*(\S+)\s*$", s)
        if m:
            if cur:
                groups[cur] = count
            cur, count = m.group(1), 0
            continue
        if cur and re.match(r"^-\s*alert:\s*\S+\s*$", s):
            count += 1
    if cur:
        groups[cur] = count
    return groups


def interval_seconds():
    m = re.search(r"^\s*evaluation_interval:\s*(\S+)\s*$",
                  PROM_YML.read_text(encoding="utf-8"), re.M)
    if not m:
        return 15.0
    raw = m.group(1)
    got = re.fullmatch(r"(\d+)(s|m)", raw)
    return float(got.group(1)) * (60 if got.group(2) == "m" else 1) if got else 15.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prom", default=os.environ.get("PROM", "http://127.0.0.1:9090"))
    args = ap.parse_args()

    groups = api_groups(args.prom)
    conf = conf_groups()
    interval = interval_seconds()
    total = sum(g["ms"] for g in groups)

    print(f"Prometheus {args.prom}：{len(groups)} 组 / {sum(g['rules'] for g in groups)} 条规则，"
          f"evaluation_interval = {interval:.0f}s")
    for g in sorted(groups, key=lambda x: -x["ms"]):
        avg = g["ms"] / g["rules"] if g["rules"] else 0.0
        print(f"    {g['name']:<26} {g['rules']:>2} 条  {g['ms']:>7.2f}ms  （单条均 {avg:>5.2f}ms）")

    print("\nA 运行态与配置对得上")
    say("A1", {g["name"] for g in groups} == set(conf),
        f"组名一致：{sorted(conf)}" if {g["name"] for g in groups} == set(conf)
        else f"不一致：运行 {sorted(g['name'] for g in groups)} / 配置 {sorted(conf)}")
    bad_rules = [(g["name"], g["rules"], conf.get(g["name"])) for g in groups
                 if conf.get(g["name"]) != g["rules"]]
    say("A2", not bad_rules, "每组规则数与配置一致" if not bad_rules
        else f"条数不符：{bad_rules}")

    print("\nB 每组不超过 50ms")
    worst = max(groups, key=lambda x: x["ms"])
    say("B", worst["ms"] <= GROUP_BUDGET_MS,
        f"最贵 {worst['name']} {worst['ms']:.2f}ms（上限 {GROUP_BUDGET_MS:.0f}ms）")

    print("\nC 单条平均不超过 15ms")
    avgs = [(g["name"], g["ms"] / g["rules"] if g["rules"] else 0.0) for g in groups]
    worst_avg = max(avgs, key=lambda x: x[1])
    say("C", worst_avg[1] <= RULE_AVG_BUDGET_MS,
        f"最贵 {worst_avg[0]} 单条均 {worst_avg[1]:.2f}ms（上限 {RULE_AVG_BUDGET_MS:.0f}ms）")

    print("\nD 总耗时")
    share = total / (interval * 1000.0)
    say("D1", total <= TOTAL_BUDGET_MS, f"合计 {total:.2f}ms（上限 {TOTAL_BUDGET_MS:.0f}ms）")
    say("D2", share <= INTERVAL_SHARE,
        f"占评估周期 {share * 100:.3f}%（上限 {INTERVAL_SHARE * 100:.0f}%）")

    print("\nE 与 /metrics 交叉验证")
    met = metrics_groups(args.prom)
    say("E1", set(met) == {g["name"] for g in groups},
        f"/metrics 组名一致（{len(met)} 个）" if set(met) == {g["name"] for g in groups}
        else f"/metrics 组名不同：{sorted(set(met) ^ {g['name'] for g in groups})}")
    ratios = []
    for g in groups:
        if g["name"] in met and g["ms"] > 0 and met[g["name"]] > 0:
            ratios.append((g["name"], met[g["name"]] / g["ms"]))
    off = [(n, round(r, 2)) for n, r in ratios if not (0.1 <= r <= 10)]
    say("E2", ratios and not off,
        f"比值 {min(r for _, r in ratios):.2f}~{max(r for _, r in ratios):.2f}" if ratios and not off
        else f"口径对不上：{off}")

    print()
    if FAILS:
        print(f"结果：{len(FAILS)} 项未通过")
        for f in FAILS:
            print(f"  - {f}")
        return 1
    print("结果：5 项全部通过")
    return 0


def guarded(fn):
    def inner():
        try:
            return fn()
        except Exception:
            import traceback

            traceback.print_exc()
            print("\n  [FAIL] Z 脚本未预期异常")
            print("结果：脚本异常，按失败处理")
            return 1

    return inner


if __name__ == "__main__":
    sys.exit(guarded(main)())
