#!/usr/bin/env python3
"""给整套容器做一次体检：有没有谁悄悄死了、被 OOM 杀了、被反复重启。

为什么需要这个（第八十轮）：

- 本地 `zipkin` 容器已经 `Exited (3)` 五个小时，没有任何脚本因此变红——它既不在冒烟里，
  也不在任何 verify 里。链路追踪测试只在 CI 跑，本地这份坏掉五小时没人知道。
- 上一轮（第七十九轮）对账校验在 CI 上红了："日志 5 轮，指标 1.0"。当时怀疑是 OOM 重启，
  一查才明白是 `verify-degrade.py` 自己 `compose stop inventory-service` 又 start 造成的。
  **分不清"被测试停过"和"自己死了"，就会去修错误的东西。**

判定（任一不满足即失败）：

    A 每个容器都在 running —— 退出的容器等于这个能力已经没了
    B 有健康检查的容器都 healthy —— running 不代表能用
    C 没有被 OOM 杀死过的容器（`State.OOMKilled`）
    D 没有容器被自动重启过（`RestartCount == 0`）
    E 每个 JVM 容器的 `-Xms` 不大于 `-Xmx` —— 写反了 JVM 在初始化阶段就退出，
      连端口都不监听，日志里只有一句 `Initial heap size set to a larger value
      than the maximum heap size`（第八十二轮把 nacos XMX 单独降到 384m 时踩到）

另外打印（不判失败，但值得看）：

    - 内存占用最高的三个容器，以及各自的上限（`mem_limit` 是硬上限，撞上就 OOM）
    - 每个 Java 服务的"启动段数"：>1 说明进程重启过或被测试停过，
      这也是"日志轮数多于指标"的唯一解释——`docker logs` 跨进程累积，Micrometer 不跨。

用法：
    python3 scripts/verify-container-health.py

前置：栈已启动。只看 `com.docker.compose.project=yichen-cloud` 标签的容器，
不会碰别人的容器（`yc-*`、`asura-*` 等）。
"""

import os
import subprocess
import sys

PROJECT = os.environ.get("COMPOSE_PROJECT", "yichen-cloud")
JAVA_SERIES = [
    "gateway",
    "auth",
    "user-service",
    "product-service",
    "inventory-service",
    "order-service",
    "payment-service",
]
MEMORY_WARN_PERCENT = 90.0

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


def sh(*args, timeout=120):
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout + r.stderr


def containers():
    """返回 [{name, state, status}]，只含本项目标签的容器。"""
    code, text = sh(
        "docker",
        "ps",
        "-a",
        "--filter",
        "label=com.docker.compose.project=" + PROJECT,
        "--format",
        "{{.Names}}\t{{.State}}\t{{.Status}}",
    )
    if code != 0:
        raise RuntimeError("列容器失败: " + text.strip())
    items = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            items.append({"name": parts[0], "state": parts[1], "status": parts[2] if len(parts) > 2 else ""})
    return sorted(items, key=lambda i: i["name"])


def inspect(name, template):
    code, text = sh("docker", "inspect", "-f", template, name, timeout=30)
    return text.strip() if code == 0 else ""


def health_of(name):
    return inspect(name, "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}") or "unknown"


def oom_killed(name):
    return inspect(name, "{{.State.OOMKilled}}") == "true"


def restart_count(name):
    value = inspect(name, "{{.RestartCount}}")
    return int(value) if value.isdigit() else -1


def memory_usage():
    """{name: (usage, percent)}，取不到就跳过。"""
    code, text = sh("docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}")
    if code != 0:
        return {}
    usage = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        name = parts[0].lstrip("/")
        if not name.startswith(PROJECT + "-"):
            continue
        percent = parts[2].replace("%", "").strip()
        try:
            usage[name] = (parts[1], float(percent))
        except ValueError:
            usage[name] = (parts[1], -1.0)
    return usage


def java_started_count(name):
    code, text = sh("docker", "logs", name, timeout=120)
    if code != 0:
        return -1
    count = 0
    for line in text.splitlines():
        if "Started " in line and "Application in" in line:
            count += 1
    return count


def declared_heap(name):
    """从容器声明的环境变量里读 (-Xms, -Xmx)；容器已退出也能读，这一点很关键。

    nacos 只认 JVM_XMS/JVM_XMX（容器启动脚本拼成 -Xms/-Xmx），Java 服务读 JAVA_OPTS，
    kafka 读 KAFKA_HEAP_OPTS。写反时容器根本起不来，进程参数无处可读，只能靠这里。
    """
    env_text = inspect(name, "{{range .Config.Env}}{{println .}}{{end}}")
    xms = xmx = None
    for line in env_text.splitlines():
        key, _, value = line.partition("=")
        if key == "JVM_XMS":
            xms = to_mb(value)
        elif key == "JVM_XMX":
            xmx = to_mb(value)
        elif key in ("JAVA_OPTS", "KAFKA_HEAP_OPTS"):
            found = parse_flags(value)
            xms = found[0] if found[0] is not None else xms
            xmx = found[1] if found[1] is not None else xmx
    if xms is None or xmx is None:
        return None
    return xms, xmx


def parse_flags(text):
    xms = xmx = None
    for token in text.replace("\\n", " ").split():
        if token.startswith("-Xms"):
            xms = to_mb(token[4:])
        elif token.startswith("-Xmx"):
            xmx = to_mb(token[4:])
    return xms, xmx


def heap_args(name):
    """返回容器里 JVM 进程的 (-Xms, -Xmx)，单位统一换算成 MB；拿不到返回 None。"""
    raw = sh("docker", "exec", name, "sh", "-c", "cat /proc/1/cmdline 2>/dev/null | tr '\\0' '\n'")[1]
    if not raw.strip():
        # kafka 是 shell 启动脚本再 exec java，pid 1 不一定是 java：退回 ps 全表找 -Xmx
        raw = sh("docker", "exec", name, "sh", "-c", "ps -eo args 2>/dev/null | tr ' ' '\n' | grep -E '^-Xm'")[1]
    xms, xmx = parse_flags(raw)
    if xms is None or xmx is None:
        return None
    return xms, xmx


def to_mb(text):
    text = text.strip().lower()
    try:
        if text.endswith("g"):
            return int(float(text[:-1]) * 1024)
        if text.endswith("m"):
            return int(float(text[:-1]))
        if text.endswith("k"):
            return int(float(text[:-1]) / 1024)
        return int(int(text) / 1024 / 1024)  # 纯字节
    except ValueError:
        return None


def run():
    all_items = containers()
    if not all_items:
        bad("A 全部容器在运行", "没找到 project={} 的任何容器，栈没起来".format(PROJECT))
        return
    print("共 {} 个容器\n".format(len(all_items)))

    # ---------- A 都在 running ----------
    down = [i["name"] + "(" + i["status"] + ")" for i in all_items if i["state"] != "running"]
    if down:
        bad("A 全部容器在运行", "已退出/未运行：{}".format(", ".join(down)))
    else:
        ok("A 全部容器在运行", "{} 个容器全部 running".format(len(all_items)))

    # ---------- B 有健康检查的都 healthy ----------
    unhealthy = []
    still_starting = []
    for item in all_items:
        if item["state"] != "running":
            continue
        health = health_of(item["name"])
        if health in ("none", "unknown"):
            continue
        if health == "starting":
            # 瞬态：刚起来的容器还没跑完第一次探针，不算故障（但打出来，连续多轮都 starting 才可疑）
            still_starting.append(item["name"])
            continue
        if health != "healthy":
            unhealthy.append("{}({})".format(item["name"], health))
    if still_starting:
        print("[WARN] 健康检查还未就绪（starting）：{}".format(", ".join(still_starting)))
    if unhealthy:
        bad("B 有健康检查的都 healthy", "不健康：{}".format(", ".join(unhealthy)))
    else:
        ok("B 有健康检查的都 healthy", "带 healthcheck 的容器全部 healthy")

    # ---------- C 没有 OOM ----------
    oom = [i["name"] for i in all_items if oom_killed(i["name"])]
    if oom:
        bad("C 没有容器被 OOM 杀死", "OOMKilled：{}（mem_limit 撞顶了，调负载或调上限）".format(", ".join(oom)))
    else:
        ok("C 没有容器被 OOM 杀死", "全部 OOMKilled=false")

    # ---------- D 没有自动重启 ----------
    restarted = []
    for item in all_items:
        count = restart_count(item["name"])
        if count > 0:
            restarted.append("{}={}".format(item["name"], count))
    if restarted:
        bad("D 没有容器被自动重启", "RestartCount>0：{}".format(", ".join(restarted)))
    else:
        ok("D 没有容器被自动重启", "全部 RestartCount=0")

    # ---------- E 堆参数没写反 ----------
    jvm_containers = ["{}-{}-1".format(PROJECT, s) for s in JAVA_SERIES] + [
        "{}-nacos-1".format(PROJECT),
        "{}-kafka-1".format(PROJECT),
    ]
    inverted = []
    unreadable = []
    seen = []
    for name in jvm_containers:
        if not any(i["name"] == name for i in all_items):
            continue
        running = any(i["name"] == name and i["state"] == "running" for i in all_items)
        # 声明值优先（已退出的容器只有它能说明为什么退），进程参数作为兜底
        pair = declared_heap(name) or (heap_args(name) if running else None)
        if pair is None:
            unreadable.append(name)
            continue
        xms, xmx = pair
        if xms is None or xmx is None:
            unreadable.append(name)
            continue
        seen.append("{}=-Xms{}m/-Xmx{}m".format(name.replace(PROJECT + "-", ""), xms, xmx))
        if xms > xmx:
            inverted.append("{} -Xms{}m > -Xmx{}m".format(name, xms, xmx))
    if inverted:
        bad("E 堆参数没有写反", "XMS 大于 XMX，JVM 会初始化失败：{}".format("，".join(inverted)))
    else:
        ok("E 堆参数没有写反", "{} 个 JVM 容器 -Xms <= -Xmx（{}）".format(len(seen), "，".join(seen)))
        if unreadable:
            print("[WARN] 读不到堆参数：{}".format(", ".join(unreadable)))

    # ---------- 信息：内存最紧张的三个 ----------
    usage = memory_usage()
    if usage:
        top = sorted(usage.items(), key=lambda kv: kv[1][1], reverse=True)[:3]
        print("[INFO] 内存占用前三：{}".format("，".join("{} {} ({:.0f}%)".format(n, u, p) for n, (u, p) in top)))
        tight = [n for n, (_, p) in usage.items() if p >= MEMORY_WARN_PERCENT]
        if tight:
            print("[WARN] 内存占比 >= {:.0f}%：{}（再涨就是 OOM，实测 8m 的 alertmanager 直接 137）".format(MEMORY_WARN_PERCENT, ", ".join(tight)))

    # ---------- 信息：Java 服务的启动段数 ----------
    segments = []
    for suffix in JAVA_SERIES:
        name = "{}-{}-1".format(PROJECT, suffix)
        if not any(i["name"] == name for i in all_items):
            continue
        count = java_started_count(name)
        if count >= 0:
            segments.append("{}={}".format(suffix, count))
    if segments:
        print(
            "[INFO] Java 服务启动段数：{}{}".format(
                "，".join(segments),
                "（>1 表示进程重启过或被测试 stop/start 过：日志会跨段累积，指标不会）" if "=" in "".join(segments) else "",
            )
        )


def main():
    run()
    total = len(results)
    passed = sum(1 for good, _, _ in results if good)
    print("\n{} 项：{} 通过，{} 失败".format(total, passed, total - passed))
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())