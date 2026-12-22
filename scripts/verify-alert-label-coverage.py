#!/usr/bin/env python3
"""新加一个服务，`up` 告警的 application 会不会悄悄变空。

`YichenServiceDown` 的 `application` 不是天生就有的：`up` 只有 `job` / `instance` 两个身份标签，
所以规则里用两条 `label_replace` 按服务名正则补出 `yichen-<服务名>`。

于是有了一个必然发生的漂移：**`prometheus.yml` 的 targets 加了第 8 个服务，而规则里的正则没加。**
后果不是"少一条告警"，是这条告警的 `application` 变成空串——
`group_by: [alertname, application, instance]` 里那个键恒空，群标题渲染成「application=-」，
适配器正文「服务：-」。第九十七轮修过一次（当时只修了这 7 个），修法是枚举，枚举就会漏。

这个脚本把"两处必须一致"变成断言：

A 从 `prometheus.yml` 的 `job_name: yichen-services` 解析出 target 列表（服务名:端口）；
B 从 `rules.yml` 的 `YichenServiceDown` 里解析出 `label_replace` 的 (模板, 正则) 对；
C 两边的服务名集合必须**完全相同**（少了 → 新服务补不出 application；多了 → 正则写了幽灵服务）；
D 逐个 target 用正则模拟一遍：必须命中、application 非空、等于 `yichen-<服务名>`、且不等于 instance；
E 运行时核对：Prometheus 里 `up{job="yichen-services"}` 的 instance 集合必须与 targets 一致
  （防止"配置改了没生效"——改完 yml 要 `kill -HUP` 或重启才好）。

用法：
    python3 scripts/verify-alert-label-coverage.py

需要：Prometheus 9090（E 项要查一条即时向量）。只读，不改任何配置、不动容器。
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_PROM = os.path.join(ROOT, "deploy", "prometheus", "prometheus.yml")
DEFAULT_RULES = os.path.join(ROOT, "deploy", "prometheus", "rules.yml")
DEFAULT_PROM_URL = os.environ.get("PROM", "http://127.0.0.1:9090")
JOB = "yichen-services"
ALERT = "YichenServiceDown"

ARGS = None
results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def info(text):
    print("[INFO] {}".format(text))


def targets_of(job, path):
    """返回 [(服务名, 端口)]，顺序按文件里的顺序。"""
    with open(path, encoding="utf-8") as fp:
        cfg = yaml.safe_load(fp)
    found = []
    for scrape in cfg.get("scrape_configs") or []:
        if scrape.get("job_name") != job:
            continue
        for static in scrape.get("static_configs") or []:
            for target in static.get("targets") or []:
                host, _, port = str(target).partition(":")
                found.append((host, port))
    return found


def rule_expr(path, alert):
    with open(path, encoding="utf-8") as fp:
        cfg = yaml.safe_load(fp)
    for group in cfg.get("groups") or []:
        for rule in group.get("rules") or []:
            if rule.get("alert") == alert:
                return rule.get("expr") or ""
    return ""


def label_pairs(expr):
    """从 expr 里抠出 label_replace 的 (新值模板, 源正则)。

    只认 `"application", "<模板>", "instance", "<正则>"` 这个形状——本文件里补 application
    只有这一种写法，别为了"通用"去写一个 PromQL 解析器。
    """
    pattern = r'"application",\s*"([^"]+)",\s*"instance",\s*"([^"]+)"'
    return re.findall(pattern, expr)


def apply_pairs(instance, pairs):
    """模拟 label_replace：命中第一个就返回填好的值，一个都不命中就是空串。"""
    for template, source in pairs:
        match = re.fullmatch(source, instance)
        if match:
            value = template
            for index, group in enumerate(match.groups(), start=1):
                value = value.replace("${}".format(index), group or "")
            return value
    return ""


def query(prom_url, promql):
    url = "{}/api/v1/query?{}".format(prom_url, urllib.parse.urlencode({"query": promql}))
    with urllib.request.urlopen(url, timeout=10) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if body.get("status") != "success":
        raise RuntimeError("Prometheus 查询失败：{}".format(body.get("error")))
    return body["data"]["result"]


def main():
    prom = ARGS.prometheus
    rules = ARGS.rules
    targets = targets_of(JOB, prom)
    if not targets:
        bad("A target 列表", "{} 里没有 job_name: {}".format(prom, JOB))
        return finish()
    ok("A target 列表", "{} 个：{}".format(
        len(targets), " / ".join("{}{}".format(h, ":" + p if p else "") for h, p in targets)))

    expr = rule_expr(rules, ALERT)
    pairs = label_pairs(expr)
    if not pairs:
        bad("B label_replace", "{} 里 {} 的 expr 里找不到补 application 的映射".format(rules, ALERT))
        return finish()
    ok("B label_replace", "{} 条映射：{}".format(
        len(pairs), " / ".join(src for _, src in pairs)))

    target_names = [host for host, _ in targets]
    covered = set()
    for _, source in pairs:
        for host, _ in targets:
            match = re.fullmatch(source, "{}:0".format(host))
            if match:
                covered.add(host)
    missing = [name for name in target_names if name not in covered]
    extra = sorted(covered - set(target_names))
    if missing or extra:
        detail = []
        if missing:
            detail.append("这些 target 补不出 application：{}".format(", ".join(missing)))
        if extra:
            detail.append("正则里有不存在的服务：{}".format(", ".join(extra)))
        bad("C 两边服务名一致", "；".join(detail))
    else:
        ok("C 两边服务名一致", "{} 个服务两边逐一对上".format(len(target_names)))

    wrong = []
    for host, port in targets:
        instance = "{}:{}".format(host, port) if port else host
        value = apply_pairs(instance, pairs)
        expected = "yichen-{}".format(host)
        if value != expected:
            wrong.append("{} → {}".format(instance, value or "（空）"))
    if wrong:
        bad("D 逐个映射成 yichen-服务名", "不对的是：{}".format("；".join(wrong)))
    else:
        ok("D 逐个映射成 yichen-服务名", "{} 个 instance 都补成了 yichen-<服务名>，没有一个等于原 instance"
           .format(len(targets)))

    try:
        rows = query(ARGS.prom_url, 'up{{job="{}"}}'.format(JOB))
    except (urllib.error.URLError, OSError, RuntimeError) as exc:
        bad("E Prometheus 里的实例对得上", "查不到：{}".format(exc))
        return finish()
    live = sorted(row["metric"].get("instance", "") for row in rows)
    want = sorted("{}:{}".format(h, p) if p else h for h, p in targets)
    if live == want:
        ok("E Prometheus 里的实例对得上", "{} 个 instance 与 targets 完全一致".format(len(live)))
    else:
        bad("E Prometheus 里的实例对得上", "线上 {} 个、配置 {} 个；只在线上：{}；只在配置：{}".format(
            len(live), len(want), sorted(set(live) - set(want)) or "无",
            sorted(set(want) - set(live)) or "无"))

    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    if failed:
        for _, name, detail in failed:
            print("  失败: {} — {}".format(name, detail))
        return 1
    return 0


def guarded():
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--prometheus", default=DEFAULT_PROM, help="prometheus.yml 路径")
    parser.add_argument("--rules", default=DEFAULT_RULES, help="rules.yml 路径")
    parser.add_argument("--prom-url", default=DEFAULT_PROM_URL, help="Prometheus HTTP 地址")
    ARGS = parser.parse_args()
    try:
        return main()
    except Exception as exc:  # noqa: BLE001  兜底就是它的职责
        import traceback
        traceback.print_exc()
        bad("Z 脚本未预期异常", "{}: {}".format(type(exc).__name__, exc))
        return finish()


if __name__ == "__main__":
    sys.exit(guarded())
