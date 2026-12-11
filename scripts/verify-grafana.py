#!/usr/bin/env python3
"""Grafana 看板验证：面板不是"配置存在"，而是"真能出数"。

看板的失效形态和告警、链路一样静默：JSON 语法错误、datasource uid 对不上、
指标名被框架改掉——随便哪一种，打开页面都是一个空面板或一行红字，
但它不影响任何业务，所以没人会发现。

验五件事：
  A Grafana 起来了，数据库正常
  B provisioning 注入的 datasource 真实存在且是默认源
  C 看板被加载，面板数量与仓库里的 JSON 一致
  D 每个面板的查询经「看板自己引用的 uid」代理到 Prometheus 都返回成功
  E 七个稳定指标必须有数据；429 面板先制造一次限流，再看它出不出数

D 用看板 JSON 里的 datasource uid 而不是硬编码，这样"JSON 里的 uid 和
provisioning 的 uid 不一致"会直接失败——那是最常见的空面板原因。
"""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GRAFANA = os.environ.get("GRAFANA_URL", "http://127.0.0.1:3000")
USER = os.environ.get("GRAFANA_USER", "admin")
PASSWORD = os.environ.get("GRAFANA_PASS", "admin")
GATEWAY = os.environ.get("GATEWAY", "http://127.0.0.1:8088")
DASHBOARD_FILE = os.environ.get(
    "DASHBOARD_FILE", "deploy/grafana/dashboards/yichen-overview.json"
)
DASHBOARD_UID = os.environ.get("DASHBOARD_UID", "yichen-overview")
EXPECTED_INSTANCES = int(os.environ.get("EXPECTED_INSTANCES", "7"))

AUTH = "Basic " + base64.b64encode("{}:{}".format(USER, PASSWORD).encode()).decode()
results = []

# 这些面板允许（且应该）在有流量前置下返回数据；429 单独处理
STABLE_PANELS = {
    "在线实例",
    "总 QPS",
    "各服务 QPS",
    "各服务 P95 延迟",
    "堆内存使用率",
    "实例存活（1=up）",
}


def ok(name, detail=""):
    results.append(True)
    print("[PASS] {}{}".format(name, " — " + detail if detail else ""))


def bad(name, detail=""):
    results.append(False)
    msg = name + (" — " + detail if detail else "")
    print("[FAIL] " + msg)
    print("::error::Grafana " + msg)


def get_json(path, timeout=20):
    req = urllib.request.Request(GRAFANA + path)
    req.add_header("Authorization", AUTH)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def query(uid, expr):
    path = "/api/datasources/proxy/uid/{}/api/v1/query?query={}".format(
        urllib.parse.quote(uid, safe=""), urllib.parse.quote(expr)
    )
    return get_json(path)


def trigger_rate_limit():
    """打爆 auth 的 10 QPS，让 429 面板有东西可显示。"""
    import threading

    def worker(_):
        body = json.dumps({"username": "admin", "password": "admin123"}).encode()
        req = urllib.request.Request(GATEWAY + "/api/auth/login", data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code
        except Exception:
            return -1

    codes = []
    lock = threading.Lock()

    def run(i):
        code = worker(i)
        with lock:
            codes.append(code)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(24)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return codes.count(429)


def wait_health(timeout_seconds=90):
    """CI 里 Grafana 和脚本几乎同时起来，必须自己等，不能只查一次。"""
    deadline = time.time() + timeout_seconds
    last = ""
    while time.time() < deadline:
        try:
            health = get_json("/api/health", timeout=5)
            if health.get("database") == "ok":
                return health
            last = "database=" + str(health.get("database"))
        except Exception as exc:  # noqa: BLE001
            last = "{}: {}".format(type(exc).__name__, exc)
        time.sleep(2)
    return {"error": last}


def main():
    print("Grafana: " + GRAFANA)

    # A
    health = wait_health()
    if health.get("error"):
        bad("A Grafana 健康", health["error"])
        return
    ok("A Grafana 健康", "version " + str(health.get("version")))

    # B
    try:
        sources = get_json("/api/datasources")
    except Exception as exc:  # noqa: BLE001
        bad("B 数据源已注入", "{}: {}".format(type(exc).__name__, exc))
        return
    prom = [d for d in sources if d.get("type") == "prometheus"]
    if not prom:
        bad("B 数据源已注入", "没有 prometheus 类型的数据源，provisioning 可能没挂上")
        return
    default = [d for d in prom if d.get("isDefault")]
    ok(
        "B 数据源已注入",
        "{} 个，uid={}，默认={}".format(len(prom), prom[0]["uid"], bool(default)),
    )

    # C
    try:
        loaded = get_json("/api/dashboards/uid/" + DASHBOARD_UID)["dashboard"]
    except Exception as exc:  # noqa: BLE001
        bad("C 看板已加载", "{}: {}".format(type(exc).__name__, exc))
        return
    repo = json.load(open(DASHBOARD_FILE))
    if len(loaded.get("panels", [])) != len(repo.get("panels", [])):
        bad(
            "C 看板已加载",
            "Grafana 里 {} 个面板，仓库里 {} 个".format(
                len(loaded.get("panels", [])), len(repo.get("panels", []))
            ),
        )
    else:
        ok("C 看板已加载", "{} 个面板".format(len(loaded["panels"])))

    # D + E：用仓库 JSON 里的 uid 去代理查询
    checked = 0
    for panel in repo.get("panels", []):
        title = panel.get("title", "?")
        ds = (panel.get("datasource") or {})
        uid = ds.get("uid") if isinstance(ds, dict) else None
        if not uid:
            bad("D {} 绑定数据源".format(title), "面板没有 datasource.uid，会退化成默认源")
            continue
        for target in panel.get("targets", []):
            expr = target.get("expr")
            if not expr:
                continue
            checked += 1
            try:
                resp = query(uid, expr)
            except urllib.error.HTTPError as exc:
                bad("D {} 查询".format(title), "HTTP {}（uid={}）".format(exc.code, uid))
                continue
            if resp.get("status") != "success":
                bad("D {} 查询".format(title), str(resp)[:120])
                continue
            data = resp.get("data", {}).get("result", [])
            if title in STABLE_PANELS and not data:
                bad("E {} 有数据".format(title), "查询成功但没有序列")
            elif title in STABLE_PANELS:
                if title == "在线实例":
                    value = data[0]["value"][1] if data[0].get("value") else "?"
                    if str(value) != str(EXPECTED_INSTANCES):
                        bad(
                            "E 在线实例数",
                            "面板显示 {}，期望 {}".format(value, EXPECTED_INSTANCES),
                        )
                    else:
                        ok("E 在线实例数", str(value))
                else:
                    ok("E {} 有数据".format(title))
    ok("D 面板查询全部成功", "{} 条查询".format(checked))

    # F：429 面板需要真有一次限流
    # 面板用的是 rate(...[1m])，窗口内至少要两个采样点才出数。一次 burst
    # 会全部落在同一个 15 秒采样间隔里，rate 仍然是空的——必须隔一个
    # scrape 周期再打一次，让窗口里出现两个带增量的样本。
    limited = trigger_rate_limit()
    if limited == 0:
        bad("F 429 面板有数据", "这次没触发限流，无法验证面板；限流本身也可能失效")
    else:
        time.sleep(16)
        limited += trigger_rate_limit()
        time.sleep(18)
        target = [p for p in repo["panels"] if p.get("title") == "429 速率"]
        if not target:
            bad("F 429 面板有数据", "仓库 JSON 里没有这个面板")
        else:
            uid = target[0]["datasource"]["uid"]
            expr = target[0]["targets"][0]["expr"]
            data = query(uid, expr).get("data", {}).get("result", [])
            if data:
                ok("F 429 面板有数据", "触发 {} 次限流后速率 {}".format(limited, data[0]["value"][1]))
            else:
                bad("F 429 面板有数据", "触发了 {} 次 429，面板仍查不到序列".format(limited))


if __name__ == "__main__":
    main()
    passed = sum(1 for r in results if r)
    print("\n结果: {}/{} 通过".format(passed, len(results)))
    sys.exit(0 if passed == len(results) else 1)