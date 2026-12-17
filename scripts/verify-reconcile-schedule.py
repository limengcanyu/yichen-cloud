#!/usr/bin/env python3
"""库存对账的定时任务必须真的在跑 —— 而不是"注解写好了、没人调用"。

背景（第七十九轮发现）：`InventoryReconcileJob` 上有 `@Scheduled`，但 inventory 服务的
启动类没有 `@EnableScheduling`。于是 Boot 根本不注册调度线程池，这个任务**一次都没执行过**——
容器跑了 56 分钟，日志里一条"库存对账"都没有。更糟的是当时无从发现：原来的日志只在
"补到了东西"时才打，所以"跑过但没孤儿"和"根本没跑"在日志上长得一模一样。

这个脚本钉五件事：

    A 调度线程真的存在（容器内核线程名里有 sched-inventory-*）
    B **观察窗口内 runs_total 必须再涨一次**——只看到"已经跑过 N 轮"是不够的：
      N 可能是半小时前攒下的，任务现在停了照样是 N。第八十二轮的 CI 上这一步 0 秒就通过，
      因为历史计数早就 ≥1，等于什么都没验
    C 日志里出现"库存对账完成"，且每轮一条
    D 对账水位写进了 Redis 并往前推了（证明真的在扫流水，不是空转）——
      为此脚本自己造一条"订单存在"的 DEDUCT 流水（见 seed_probe），不依赖前面步骤的残留
    E 当前进程的日志轮数与指标轮数对得上（防止"计数器涨了但任务没干活"）

另外会打印容器重启次数：`docker logs` 是跨进程累积的，容器重启过就必然"日志 5 轮、指标 1.0"，
那是重启不是计数错（CI 上真踩到过一次）。

用法：
    python3 scripts/verify-reconcile-schedule.py

前置：inventory 容器已启动。等待窗口由容器里的 `RECONCILE_INTERVAL` 推算（interval + 60 秒，
最多 300 秒），所以脚本会真的等一个调度周期过去。长期挂着跑的栈也能跑——它比的是
"进入脚本时的计数"和"窗口结束时的计数"，与历史累计无关。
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
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()
ORDER_SCHEMA = "yichen_order"
INVENTORY_SCHEMA = "yichen_inventory"
PROBE_PREFIX = "RCS-"
PROBE_ORDER_ID = 915000000000000001
PROBE_PRODUCT_ID = 1002
WAIT_RUN_SECONDS = 300  # 只在读不到容器声明的间隔时兜底
# 窗口要能盖住"一个完整调度周期"：本地默认 600s 间隔时窗口 660s，
# 设成固定的 300s 就会在默认配置下误报（间隔比窗口还长，永远等不到）
MAX_GROWTH_WINDOW = 660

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


def sql(schema, statement):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", schema, "-e", statement],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def seed_probe():
    """造一条"订单存在"的 DEDUCT 流水，让对账这一轮有东西可扫。

    为什么必须自己造：`findOrphanDeductCandidates` 要求 DEDUCT 且
    `create_time < now - 5min`，扫不到候选就 `break`，**水位一次都不会写**。
    第八十八轮把集成验证拆成两个 job 后这件事立刻暴露——B 的独立栈里前面没有任何步骤
    造过库存流水，D 直接红在 `cursor=None`。在旧的单 job 里它能过，纯粹因为邻居留下了数据。
    这类"靠邻居活着"的脚本，换个执行顺序就会红，而红的原因和脚本想验的事毫无关系。

    为什么造"订单存在"的那种：对账对每条候选先问订单服务 `exists`，存在就跳过（不动库存）；
    不存在才真回补。所以这条流水只让水位前进，不改任何商品的 available。

    流水 id 必须**紧贴当前水位往上**一格，不能写死一个"看起来很大的号"：
    候选条件是 `id > cursor`，第一次写死 9.15e18 就踩了——本地 cursor 已被真实流水推到
    2.13e18（雪花号），但那次 D 是绿的，绿在"水位本来就有值"，跟探针一点关系都没有。
    写死小号 = 假绿；写死一个接近 BIGINT 上限的号 = 假绿没了，但会把水位推到天花板，
    之后所有真实流水都落在水位下面，对账从此不再处理任何东西。
    紧贴水位 +1 两个毛病都没有：雪花号单调递增，这一轮之后产生的流水依旧在水位之上。
    """
    cleanup_probe()
    max_seen = max(int(redis_cursor() or 0), int(sql(INVENTORY_SCHEMA, "SELECT IFNULL(MAX(id), 0) FROM t_inventory_log;") or 0))
    probe_log_id = max_seen + 1
    sql(
        ORDER_SCHEMA,
        "INSERT INTO t_order (id, order_no, user_id, total_amount, status, payment_no,"
        " stock_released, release_attempts, create_time, update_time, deleted, version) VALUES"
        " ({}, '{}PROBE', 2, 9.90, 'PAID', NULL, 0, 0, NOW(), NOW(), 0, 0);".format(
            PROBE_ORDER_ID, PROBE_PREFIX
        ),
    )
    sql(
        INVENTORY_SCHEMA,
        "INSERT INTO t_inventory_log (id, order_no, product_id, quantity, type, create_time,"
        " update_time, deleted, version) VALUES"
        " ({}, '{}PROBE', {}, 1, 'DEDUCT', NOW() - INTERVAL 10 MINUTE, NOW(), 0, 0);".format(
            probe_log_id, PROBE_PREFIX, PROBE_PRODUCT_ID
        ),
    )
    return probe_log_id, sql(
        INVENTORY_SCHEMA,
        "SELECT COUNT(*) FROM t_inventory_log WHERE order_no = '{}PROBE' AND type = 'DEDUCT';".format(
            PROBE_PREFIX
        ),
    )


def cleanup_probe():
    sql(INVENTORY_SCHEMA, "DELETE FROM t_inventory_log WHERE order_no LIKE '{}%';".format(PROBE_PREFIX))
    sql(ORDER_SCHEMA, "DELETE FROM t_order_item WHERE order_no LIKE '{}%';".format(PROBE_PREFIX))
    sql(ORDER_SCHEMA, "DELETE FROM t_order WHERE order_no LIKE '{}%';".format(PROBE_PREFIX))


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


def declared_interval_seconds():
    """容器里声明的对账间隔（RECONCILE_INTERVAL=120s / 10m），读不到返回 None。"""
    env_text = sh("docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", CONTAINER, timeout=30)[1]
    for line in env_text.splitlines():
        key, _, value = line.partition("=")
        if key != "RECONCILE_INTERVAL":
            continue
        match = re.match(r"^(\d+)([smh]?)$", value.strip())
        if not match:
            return None
        number, unit = int(match.group(1)), match.group(2) or "s"
        return number * {"s": 1, "m": 60, "h": 3600}[unit]
    return None


def growth_window_seconds():
    """窗口取"一个调度周期 + 60 秒余量"。间隔越长等得越久，这是物理下限，不是可以调参绕过的。"""
    declared = declared_interval_seconds()
    if declared is None:
        return WAIT_RUN_SECONDS, "读不到 RECONCILE_INTERVAL，按默认 {} 秒".format(WAIT_RUN_SECONDS)
    window = min(declared + 60, MAX_GROWTH_WINDOW)
    return window, "间隔 {} 秒，窗口 {} 秒".format(declared, window)


def wait_runs_grow(baseline, timeout, interval=5.0):
    """等到 runs_total > baseline；返回 (最新值, 实际等待秒数)。"""
    started = time.time()
    value = metric("yichen_inventory_reconcile_runs_total")
    while time.time() - started < timeout:
        if value is not None and value > baseline:
            return value, round(time.time() - started, 1)
        time.sleep(interval)
        value = metric("yichen_inventory_reconcile_runs_total")
    return value, round(time.time() - started, 1)


def run():
    # ---------- 0 造一条可被扫到的流水 ----------
    probe_log_id, seeded = seed_probe()
    if seeded == "1":
        ok(
            "0 造了一条可扫的 DEDUCT 流水",
            "{}PROBE id={}（紧贴水位 +1；订单存在，对账只会跳过它、推进水位）".format(PROBE_PREFIX, probe_log_id),
        )
    else:
        bad("0 造了一条可扫的 DEDUCT 流水", "落库失败，实际 {} 条".format(seeded))
        return

    # ---------- A 调度线程 ----------
    names = thread_names()
    if names:
        ok("A 调度线程已创建", "内核线程名 {}".format(names))
    else:
        bad(
            "A 调度线程已创建",
            "容器里没有任何 sched-* 线程：@EnableScheduling 没生效，@Scheduled 只是一段没人调用的代码",
        )

    # ---------- B 观察窗口内必须再涨一次 ----------
    window, window_note = growth_window_seconds()
    print("[INFO] 对账观察窗口 {}（{}）".format(window, window_note))
    baseline = metric("yichen_inventory_reconcile_runs_total")
    if baseline is None:
        bad("B 观察窗口内又跑了一轮", "读不到 runs_total，/actuator/prometheus 没起来或指标名改了")
        return
    runs, waited = wait_runs_grow(baseline, window)
    if runs is not None and runs > baseline:
        ok(
            "B 观察窗口内又跑了一轮",
            "runs_total {} → {}，等了 {} 秒（{}）".format(int(baseline), int(runs), waited, window_note),
        )
    else:
        bad(
            "B 观察窗口内又跑了一轮",
            "{} 秒内 runs_total 一直停在 {}（{}）：任务已经不再执行，"
            "而「计数 ≥1」只能说明它过去跑过".format(window, int(baseline), window_note),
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
    if cursor and cursor >= probe_log_id:
        ok("D 对账水位已推进", "{}={}（≥ 探针 {}）".format(CURSOR_KEY, cursor, probe_log_id))
    else:
        bad(
            "D 对账水位已推进",
            "Redis 里 {}={}，探针 id={}：这一轮没扫到任何流水，任务在空转".format(
                CURSOR_KEY, cursor, probe_log_id
            ),
        )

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
    try:
        run()
    finally:
        try:
            cleanup_probe()
        except Exception as exc:  # noqa: BLE001
            print("清理失败（不影响结论）: {}".format(exc))
    total = len(results)
    passed = sum(1 for good, _, _ in results if good)
    print("\n{} 项：{} 通过，{} 失败".format(total, passed, total - passed))
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())