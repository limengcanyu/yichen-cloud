#!/usr/bin/env python3
"""库存对账的定时任务必须真的在跑 —— 而不是"注解写好了、没人调用"。

背景（第七十九轮发现）：`InventoryReconcileJob` 上有 `@Scheduled`，但 inventory 服务的
启动类没有 `@EnableScheduling`。于是 Boot 根本不注册调度线程池，这个任务**一次都没执行过**——
容器跑了 56 分钟，日志里一条"库存对账"都没有。更糟的是当时无从发现：原来的日志只在
"补到了东西"时才打，所以"跑过但没孤儿"和"根本没跑"在日志上长得一模一样。

这个脚本钉五件事：

    A 调度线程真的存在（容器内核线程名里有 sched-inventory-*）
    B 指标 yichen_inventory_reconcile_runs_total >= 1：每轮都计数，空轮也算
    C 日志里出现"库存对账完成"，且每轮一条
    D 对账水位写进了 Redis 并往前推了（证明真的在扫流水，不是空转）
    E 当前进程的日志轮数与指标轮数对得上（防止"计数器涨了但任务没干活"）

另外会打印容器重启次数：`docker logs` 是跨进程累积的，容器重启过就必然"日志 5 轮、指标 1.0"，
那是重启不是计数错（CI 上真踩到过一次）。

用法：
    python3 scripts/verify-reconcile-schedule.py

前置：inventory 容器已启动。首轮在启动后 initial-delay（本地 60 秒、CI 20 分钟），脚本最多等 300 秒。
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

INVENTORY = os.environ.get("INVENTORY_URL", "http://127.0.0.1:8203")
CONTAINER = os.environ.get("INVENTORY_CONTAINER", "yichen-cloud-inventory-service-1")
REDIS_CONTAINER = os.environ.get("REDIS_CONTAINER", "yichen-cloud-redis-1")
CURSOR_KEY = "yichen:inventory:reconcile:cursor"
WAIT_RUN_SECONDS = 300

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


def sh(*args, timeout=60):
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout + r.stderr


def metric(name):
    """从 prometheus 端点读一个 counter 的值；没有这个指标时返回 None。"""
    code, text = sh("curl", "-s", INVENTORY + "/actuator/prometheus", timeout=30)
    if code != 0:
        return None
    for line in text.splitlines():
        if line.startswith(name + "{"):
            try:
                return float(line.rsplit(" ", 1)[1])
            except (IndexError, ValueError):
                return None
    return None


def current_process_logs():
    """只取最后一次启动之后的日志。

    `docker logs` 跨进程累积，而 Micrometer 的计数器只活在当前进程里：容器重启一次，
    日志就多一份、指标却从 0 重来。按"Started InventoryServiceApplication"切段，
    两边才是同一个口径（CI 上确实见过日志 5 轮 / 指标 1.0）。
    """
    code, text = sh("docker", "logs", CONTAINER, timeout=60)
    if code != 0:
        return text
    marker = "Started InventoryServiceApplication"
    index = text.rfind(marker)
    return text if index < 0 else text[index:]


def process_starts():
    """日志里出现过几次"启动完成"：>1 就说明这个进程重启过（手动 restart 也数得上）。"""
    code, text = sh("docker", "logs", CONTAINER, timeout=60)
    return text.count("Started InventoryServiceApplication") if code == 0 else -1


def container_restarts():
    code, text = sh("docker", "inspect", "-f", "{{.RestartCount}}", CONTAINER, timeout=30)
    value = text.strip()
    return int(value) if code == 0 and value.isdigit() else -1


def reconcile_logs():
    """当前进程里每一轮"库存对账完成"的行。"""
    text = current_process_logs()
    lines = [line for line in text.splitlines() if "库存对账完成" in line]
    runs = []
    for line in lines:
        scanned = re.search(r"扫描=(\d+)", line)
        reconciled = re.search(r"回补=(\d+)", line)
        runs.append((int(scanned.group(1)) if scanned else -1, int(reconciled.group(1)) if reconciled else -1))
    return runs


def thread_names():
    """容器内核线程名（Linux comm 截断到 15 字符：sched-inventory-1 → sched-inventory）。"""
    code, text = sh(
        "docker", "exec", CONTAINER, "sh", "-c", "for f in /proc/1/task/*/comm; do cat $f; done", timeout=60
    )
    if code != 0:
        return []
    return sorted({name.strip() for name in text.splitlines() if name.strip().startswith("sched-")})


def redis_cursor():
    code, text = sh("docker", "exec", REDIS_CONTAINER, "redis-cli", "get", CURSOR_KEY, timeout=30)
    if code != 0:
        return None
    value = text.strip()
    return int(value) if value.isdigit() else None


def wait_runs_at_least(target, timeout=WAIT_RUN_SECONDS, interval=5.0):
    deadline = time.time() + timeout
    value = metric("yichen_inventory_reconcile_runs_total")
    while time.time() < deadline and (value is None or value < target):
        time.sleep(interval)
        value = metric("yichen_inventory_reconcile_runs_total")
    return value


def run():
    # ---------- A 调度线程 ----------
    names = thread_names()
    if names:
        ok("A 调度线程已创建", "内核线程名 {}".format(names))
    else:
        bad(
            "A 调度线程已创建",
            "容器里没有任何 sched-* 线程：@EnableScheduling 没生效，@Scheduled 只是一段没人调用的代码",
        )

    # ---------- B 指标：每轮都计数 ----------
    runs = wait_runs_at_least(1)
    if runs is not None and runs >= 1:
        ok("B 对账至少执行过一轮", "yichen_inventory_reconcile_runs_total={}".format(runs))
    else:
        bad(
            "B 对账至少执行过一轮",
            "{} 秒内 runs_total 仍是 {}：任务没被调度".format(WAIT_RUN_SECONDS, runs),
        )
        return

    # ---------- C 每轮一条日志 ----------
    logs = reconcile_logs()
    if logs:
        ok("C 每轮都有执行日志", "共 {} 轮，最新一轮 扫描={} 回补={}".format(len(logs), logs[-1][0], logs[-1][1]))
    else:
        bad("C 每轮都有执行日志", "日志里没有「库存对账完成」，跑了也不留痕")

    # ---------- D 水位在 Redis 里且前进过 ----------
    cursor = redis_cursor()
    if cursor and cursor > 0:
        ok("D 对账水位已推进", "{}={}".format(CURSOR_KEY, cursor))
    else:
        bad("D 对账水位已推进", "Redis 里 {}={}：一轮都没扫到流水".format(CURSOR_KEY, cursor))

    # ---------- E 当前进程的日志轮数与指标轮数一致 ----------
    if runs is not None and abs(float(len(logs)) - runs) <= 1:
        ok("E 轮数与指标一致", "当前进程日志 {} 轮 / 指标 {}（允许差 1：采样瞬间新增一轮）".format(len(logs), runs))
    else:
        bad("E 轮数与指标一致", "当前进程日志 {} 轮，指标 {}：计数器和实际执行不同步".format(len(logs), runs))

    # ---------- F 诊断：进程重启迹象 ----------
    starts = process_starts()
    restarts = container_restarts()
    print(
        "[INFO] 日志里的启动段数 {}，容器 RestartCount {}"
        "（>1 段说明进程重启过：日志跨进程累积，指标只算当前进程，这是 E 项要按段切的原因）".format(starts, restarts)
    )


def main():
    run()
    total = len(results)
    passed = sum(1 for good, _, _ in results if good)
    print("\n{} 项：{} 通过，{} 失败".format(total, passed, total - passed))
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())