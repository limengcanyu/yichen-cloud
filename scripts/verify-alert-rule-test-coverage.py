#!/usr/bin/env python3
"""校验：每条告警规则都有 promtool 用例，且用例里没有指向空气的规则名。

为什么要有它：`promtool test rules` 只跑"测试文件里写了什么"，
它不会告诉你"rules.yml 里有一条规则压根没被测试过"。
所以新加一条规则、忘了加用例，CI 依旧是绿的——
而没被测试过的规则，恰恰是最容易写错 label 名或阈值方向的那一条。

五项：
  A 规则清单本身：条数、重名、命名前缀
  B 测试用例里的 alertname 都能在 rules.yml 里找到（防规则改名后测试还指着旧名）
  C 每条规则至少被一个 alert_rule_test 引用
  D 逐条打印被引用次数（一条规则只测"触发"没测"不触发"也是弱覆盖，这里看得见）
  E 真跑一遍 promtool（在 prometheus 容器里），确认这些用例本身是绿的

用法：
  scripts/verify-alert-rule-test-coverage.py
  scripts/verify-alert-rule-test-coverage.py --rules /tmp/x.yml --tests /tmp/y.yml
  scripts/verify-alert-rule-test-coverage.py --skip-promtool
"""

import argparse
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RULES = ROOT / "deploy" / "prometheus" / "rules.yml"
DEFAULT_TESTS = ROOT / "deploy" / "prometheus" / "rules_test.yml"
DEFAULT_CONTAINER = os.environ.get("PROM_CONTAINER", "yichen-cloud-prometheus-1")
PREFIX = "Yichen"
# 设计上永远 firing 的心跳（vector(1) 类）：不存在"不触发"这种情形，豁免两处断言
ALWAYS_FIRING = {"YichenWatchdog"}

FAILS = []


def say(tag, ok, text):
    mark = "OK  " if ok else "FAIL"
    print(f"  [{mark}] {tag} {text}")
    if not ok:
        FAILS.append(f"{tag} {text}")


def read(path):
    return Path(path).read_text(encoding="utf-8")


def parse_alerts(text):
    """按行扫出 `- alert: X`，带上它所属的 group 名（最近一个 `- name:`）。"""
    out = []
    group = "?"
    for line in text.splitlines():
        s = line.strip()
        m = re.match(r"^-\s*name:\s*(\S+)\s*$", s)
        if m:
            group = m.group(1)
            continue
        m = re.match(r"^-\s*alert:\s*(\S+)\s*$", s)
        if m:
            out.append((m.group(1), group))
    return out


def parse_test_blocks(text):
    """返回 [(块序号, [alertname, ...]), ...]。

    以 `alert_rule_test:` 开一个块，遇到下一个 `- interval:` 或 `input_series:`
    就算这块结束——不依赖缩进层级，规则文件改缩进也不会把统计搞乱。
    """
    blocks = []
    cur = None
    for line in text.splitlines():
        s = line.strip()
        if s == "alert_rule_test:":
            if cur is not None:
                blocks.append(cur)
            cur = []
            continue
        if cur is not None and (s.startswith("- interval:") or s == "input_series:"):
            blocks.append(cur)
            cur = None
            continue
        m = re.match(r"^alertname:\s*(\S+)\s*$", s)
        if m and cur is not None:
            cur.append(m.group(1))
    if cur is not None:
        blocks.append(cur)
    return [(i + 1, b) for i, b in enumerate(blocks)]


def promtool(container, rules, tests):
    """把两份文件塞进容器的同一个临时目录再跑，因为测试里的 rule_files 是相对路径。"""
    box = f"/tmp/rulecov-{os.getpid()}"
    steps = [
        ["docker", "exec", "-u", "0", container, "rm", "-rf", box],
        ["docker", "exec", "-u", "0", container, "mkdir", "-p", box],
        ["docker", "cp", str(rules), f"{container}:{box}/rules.yml"],
        ["docker", "cp", str(tests), f"{container}:{box}/rules_test.yml"],
    ]
    # docker cp 落进去的文件是 root:root 0600，容器里 prometheus 用户读不了，
    # 必须放开权限再跑，否则 promtool 报 `open ...: permission denied`。
    steps.append(["docker", "exec", "-u", "0", container, "chmod", "-R", "a+r", box])
    for cmd in steps:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            last = (r.stderr or r.stdout).strip().splitlines()[-1:] or [""]
            return False, f"{cmd[0]} {cmd[-1]}: {last[0][:160]}"
    r = subprocess.run(
        ["docker", "exec", container, "/bin/promtool", "test", "rules", f"{box}/rules_test.yml"],
        capture_output=True,
        text=True,
        timeout=180,
    )
    subprocess.run(["docker", "exec", "-u", "0", container, "rm", "-rf", box],
                   capture_output=True, timeout=30)
    out = (r.stdout or "") + (r.stderr or "")
    tail = [x for x in out.strip().splitlines() if x.strip()]
    return r.returncode == 0, " | ".join(tail[-2:])[:220] if tail else "(无输出)"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rules", default=str(DEFAULT_RULES))
    ap.add_argument("--tests", default=str(DEFAULT_TESTS))
    ap.add_argument("--container", default=DEFAULT_CONTAINER)
    ap.add_argument("--skip-promtool", action="store_true")
    args = ap.parse_args()

    print(f"规则：{args.rules}")
    print(f"用例：{args.tests}")

    alerts = parse_alerts(read(args.rules))
    names = [n for n, _ in alerts]
    blocks = parse_test_blocks(read(args.tests))
    refs = Counter(n for _, b in blocks for n in b)

    print("\nA 规则清单")
    dup = [n for n, c in Counter(names).items() if c > 1]
    say("A1", bool(names), f"{len(names)} 条规则，来自 {len({g for _, g in alerts})} 个 group")
    say("A2", not dup, "无重名" if not dup else f"重名：{dup}")
    bad = [n for n in names if not n.startswith(PREFIX)]
    say("A3", not bad, "命名前缀统一" if not bad else f"不符合 {PREFIX} 前缀：{bad}")

    print("\nB 用例里的规则名都真实存在")
    known = set(names)
    ghost = sorted({n for n in refs if n not in known})
    say("B1", not ghost, "无孤儿用例" if not ghost else f"测试指向不存在的规则：{ghost}")

    print("\nC 每条规则都有用例")
    missing = sorted(known - set(refs))
    say("C1", not missing, f"{len(known)} 条规则全覆盖" if not missing
        else f"没有用例的规则 {len(missing)} 条：{missing}")

    print("\nD 覆盖强度")
    print(f"  用例块 {len(blocks)} 个，引用 {sum(refs.values())} 次")
    thin = []
    for n in sorted(known):
        c = refs.get(n, 0)
        if c == 1 and n not in ALWAYS_FIRING:
            thin.append(n)
        mark = " (永真)" if n in ALWAYS_FIRING else ""
        print(f"    {c:>2}  {n}{mark}")
    say("D1", not thin, "每条规则至少两处断言" if not thin
        else f"只断言了一次（要么只测触发、要么只测不触发）：{thin}")

    if args.skip_promtool:
        print("\nE promtool 实跑 —— 已按参数跳过")
    else:
        print("\nE promtool 实跑")
        ok, detail = promtool(args.container, args.rules, args.tests)
        say("E1", ok, detail)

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
