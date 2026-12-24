#!/usr/bin/env python3
"""审计"每个 yichen_ 指标都有人看"。

第九十轮的教训：`rules.yml` 里没有引用、线上也没人用的指标，靠人去翻是翻不出来的——
那一轮手工数才发现 25 个 yichen_ 指标里只有 10 个被规则引用，其中两个是真盲区
（对账计数器停了库存会漂移、回补积压停了 stuck 永远为 0），三轮都没人发现。

这个脚本把那次数人头变成 CI 的一步，规则是"要么有规则，要么在
deploy/prometheus/metric-coverage.yml 里写清楚为什么不设规则"：

A 代码里声明的每个 yichen_ 指标，都被 rules.yml 引用或被白名单登记；
  这里的"代码"除了 Java 源码，还包括 metric-coverage.yml 里的 declared_extra——
  有些指标是 Python 脚本在 /metrics 里现写的（群的适配器、死信守护进程），
  Java 扫描永远看不到它们，但它们是真实存在的指标，也要有归宿；
B 线上真有样本的每个 yichen_ 指标，同样被引用或被登记（防动态注册绕过 A 的静态扫描）；
C 白名单自身自洽：键必须是真实存在的指标名，理由不能是空话（>= 12 字）；
D 规则引用的 yichen_ 指标名必须真的存在（改错名会让规则静默失明，promtool 拦不住）；
E 规则引用但此刻没有样本的指标（CI 里没触发），只提示不判红；
F 按 uri 分组的规则前提：uri 模板基数必须有界（> 60 说明混进了未模板化的路径）。

用法：
    python3 scripts/verify-metric-coverage.py

负向验证：
    拷 metric-coverage.yml 到 /tmp 删掉一条    → A 红（该指标既没规则也没登记）
    拷 metric-coverage.yml 到 /tmp 加个不存在的名字 → C 红
    拷 rules.yml 到 /tmp 把指标名改错           → D 红
"""

import json
import os
import re
import sys
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROMETHEUS = os.environ.get("PROMETHEUS", "http://127.0.0.1:9090")
RULES = os.environ.get("RULES", os.path.join(ROOT, "deploy/prometheus/rules.yml"))
COVERAGE = os.environ.get("COVERAGE", os.path.join(ROOT, "deploy/prometheus/metric-coverage.yml"))
PREFIX = "yichen_"
MAX_URI_CARDINALITY = 60

# 只在声明的地方找指标名：main 源码（test 里会写假名字做断言，不能算数）
SOURCE_DIRS = ["yichen-services", "yichen-platform", "yichen-common", "yichen-api"]
NAME_RE = re.compile(r'"(yichen_[a-z0-9_]+)"')

problems = []


def ok(msg):
    print("✓ " + msg)


def bad(msg):
    print("✗ " + msg)
    problems.append(msg)


def note(msg):
    print("· " + msg)


def get_json(path, params=None):
    url = PROMETHEUS + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def live_metrics():
    """有样本的 yichen_ 指标名。用 query 而不是 /label/__name__/values：
    后者会保留 5 分钟的陈旧名字（负向验证改名后的残留），拿去比对会凭空多出指标。"""
    data = get_json("/api/v1/query", {"query": 'count by (__name__) ({__name__=~"yichen_.*"})'})
    if data.get("status") != "success":
        raise RuntimeError("查询失败：指标名清单")
    return {item["metric"]["__name__"] for item in data["data"]["result"]}


def declared_metrics():
    """main 源码里声明的指标名。"""
    names = set()
    for top in SOURCE_DIRS:
        for base, _dirs, files in os.walk(os.path.join(ROOT, top)):
            if os.sep + "src" + os.sep + "test" in base:
                continue
            for name in files:
                if not name.endswith(".java"):
                    continue
                with open(os.path.join(base, name), encoding="utf-8") as fp:
                    names.update(NAME_RE.findall(fp.read()))
    return names


def referenced_metrics():
    with open(RULES, encoding="utf-8") as fp:
        text = fp.read()
    return set(re.findall(r"yichen_[a-z0-9_]+", text))


def load_coverage():
    import yaml

    with open(COVERAGE, encoding="utf-8") as fp:
        doc = yaml.safe_load(fp) or {}
    items = doc.get("whitelist") or []
    whitelist = {item.get("metric"): (item.get("reason") or "").strip() for item in items}
    # 脚本现写的指标（alert-forward.py / watchdog-guard.py 的 /metrics）。
    # 只扫 Java 源码的话，它们在 D 里会被判成"规则引用了不存在的指标名"。
    extra = set(doc.get("declared_extra") or [])
    return whitelist, extra


def check_uri_cardinality():
    data = get_json(
        "/api/v1/query",
        {"query": 'count by (uri) (http_server_requests_seconds_count{job="yichen-services"})'},
    )
    uris = sorted(item["metric"].get("uri", "?") for item in data["data"]["result"])
    if len(uris) > MAX_URI_CARDINALITY:
        bad("F uri 模板基数 %d 超过 %d：有未模板化的路径混进来了（%s…）"
            % (len(uris), MAX_URI_CARDINALITY, ", ".join(uris[:5])))
    else:
        ok("F uri 模板 %d 个，按接口分组安全（上限 %d）" % (len(uris), MAX_URI_CARDINALITY))


def main():
    declared = declared_metrics()
    live = live_metrics()
    referenced = referenced_metrics()
    whitelist, extra = load_coverage()
    declared |= extra

    watched = referenced | set(whitelist)
    print("统计：声明 %d 个（Java %d + 脚本 %d）/ 线上有样本 %d 个 / 规则引用 %d 个 / 白名单 %d 个"
          % (len(declared), len(declared) - len(extra), len(extra), len(live),
             len(referenced), len(whitelist)))

    # A：声明过的指标一个都不能没人看
    missing = sorted(declared - watched)
    if missing:
        bad("A 有 %d 个指标既没有规则也没登记白名单：%s" % (len(missing), ", ".join(missing)))
    else:
        ok("A 源码声明的 %d 个指标都有归宿（规则或白名单理由）" % len(declared))

    # B：线上真有样本的也要有归宿（覆盖动态注册、或代码里没写全名的情况）
    unknown = sorted(live - watched)
    if unknown:
        bad("B 线上有 %d 个指标既没有规则也没登记白名单：%s" % (len(unknown), ", ".join(unknown)))
    else:
        ok("B 线上有样本的 %d 个指标都有归宿" % len(live))

    # C：白名单不能写错名字，也不能写空话
    ghosts = sorted(set(whitelist) - declared)
    short = sorted(name for name, reason in whitelist.items() if len(reason) < 12)
    if ghosts:
        bad("C 白名单里有源码中不存在的指标名：%s" % ", ".join(ghosts))
    if short:
        bad("C 白名单里这些条目没写清理由（< 12 字）：%s" % ", ".join(short))
    if not ghosts and not short:
        ok("C 白名单 %d 条都指向真实指标，且都有具体理由" % len(whitelist))

    # D：规则引用的名字必须真实存在，否则规则在对着空气喊
    referenced_yichen = {name for name in referenced if name.startswith(PREFIX)}
    wrong = sorted(referenced_yichen - declared - live)
    if wrong:
        bad("D 规则引用了不存在的指标名：%s" % ", ".join(wrong))
    else:
        ok("D 规则引用的 %d 个指标名都存在" % len(referenced_yichen))

    # E：引用得到但此刻没样本，只是"这轮没触发"，不判红
    silent = sorted(referenced_yichen - live)
    if silent:
        note("E 规则引用、但此刻没有样本（本轮未触发，不算问题）：%s" % ", ".join(silent))
    else:
        ok("E 规则引用的指标当前都有样本")

    check_uri_cardinality()

    print()
    if problems:
        print("失败 %d 项" % len(problems))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
