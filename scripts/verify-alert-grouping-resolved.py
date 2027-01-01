#!/usr/bin/env python3
"""同一条规则、两个服务同时宕，解除的时候到底发几页、页里装谁。

前面几轮把这条链路一段段走通了：规则算得对、路由通、载荷形态对、群文案对。
但都是在**一个组**里验的。真实值班最常见的形态是"两个服务一起挂"，
这时候 Alertmanager 的分组与"部分恢复"语义才是要命的地方：

  - 两个服务都宕 → 是按 `group_by` 各发一页，还是合成一页？
  - 先起其中一个 → 解除页里会不会把**还在响的那个**也算进"已恢复"？
    值班看到「告警恢复」就关单，这一步错了就是漏单。

用真规则 `YichenServiceDown`（`up{job="yichen-services"} == 0`、`for: 1m`）跑：
同时 `docker stop` order 与 payment 两个容器 → 两边各响一页 →
只 `docker start` order → 验 order 的解除页只装 order、payment 此刻没有任何解除推送 →
再 `docker start` payment → 验 payment 的解除页只装 payment。

顺带把这条规则的 `application` 补上：`up` 只有 job/instance 两个身份标签，
原来的表达式出来之后 `application` 是空的，群标题就渲染成「application=-」、
正文「服务：-」——分组也就只能靠 instance。规则里加了 `label_replace`
从 instance 推 `yichen-xxx`，这一轮的 B 项正是验它真的生效。

A 两个服务同时宕之后，9099 上收到**两页**触发推送（alertname 相同、application 不同 → 两组）；
B 每页的 `groupLabels.application` 与 `alerts[].labels.application` 都是真服务名
  （`yichen-order-service` / `yichen-payment-service`），不是空、不是 `-`；
C 每页只装自己那条：页内没有对方的 application、`instance` 与所属组对得上；
D 只起 order 之后，AM 里 order 那条消失、payment 那条还在（部分恢复，不是全恢复）；
E order 的解除页只装 order 一条，`status=resolved`、`endsAt` 非空且晚于 `startsAt`；
F 此刻 payment **没有**任何解除推送——还在响的不能被算成恢复；
G payment 也起来之后，它的解除页同样只装自己一条；
H 两个 application 各自 firing/resolved 恰好一页，共四页，没有一页把两个服务装在一起。

用法：
    python3 scripts/verify-alert-grouping-resolved.py
    python3 scripts/verify-alert-grouping-resolved.py --negative   # 负向：证明 B/C/H 会红

负向把 `group_by` 临时改成 `[alertname]`（原地写 + 热加载 + 还原），用两条探针告警
替代真停机——只要页数从 2 掉到 1，就证明"按服务分开"这件事是 `group_by` 给的，
脚本的断言也确实盯着它。约 30 秒，不动业务服务。

需要：Prometheus 9090、Alertmanager 9093、9099 空闲、order/payment 两个容器在跑。
"""

import json
import os
import subprocess
import sys

import sink_guard
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

PROM = "http://127.0.0.1:9090"
AM = "http://127.0.0.1:9093"
ALERT = "YichenServiceDown"
SINK_PORT = int(os.environ.get("SINK_PORT", "9099"))
SINK_OUT = os.environ.get("SINK_OUT", "/tmp/yichen-alerts.jsonl")
HERE = os.path.dirname(os.path.abspath(__file__))
AM_CONFIG = os.path.join(HERE, "..", "deploy", "alertmanager", "alertmanager.yml")

# 两个同时宕的服务：application 是规则 label_replace 补出来的，instance 是抓取目标
TARGETS = {
    "yichen-order-service": {"container": "yichen-cloud-order-service-1", "instance": "order-service:8204"},
    "yichen-payment-service": {"container": "yichen-cloud-payment-service-1", "instance": "payment-service:8205"},
}
FIRE_TIMEOUT = 300
RESOLVE_TIMEOUT = 180

results = []
own_sink = []
stopped = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))


def http(method, url, body=None, timeout=20):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, (json.loads(text) if text else None)
    except urllib.error.HTTPError as ex:
        text = ex.read().decode("utf-8")
        try:
            return ex.code, json.loads(text)
        except ValueError:
            return ex.code, {"message": text}
    except (urllib.error.URLError, OSError):
        # 停服务期间端点是连不上的，那不是错误，是"还没起来/已经没了"
        return None, None


def up_value(instance):
    """`up{job="yichen-services"}` 的当前值；序列不存在返回 None。"""
    expr = 'up{{job="yichen-services", instance="{}"}}'.format(instance)
    q = urllib.parse.urlencode({"query": expr})
    with urllib.request.urlopen(PROM + "/api/v1/query?" + q, timeout=15) as resp:
        rows = json.loads(resp.read().decode("utf-8"))["data"]["result"]
    return float(rows[0]["value"][1]) if rows else None


def am_alerts():
    """AM 里当前这条规则的告警：[{application, instance, state, startsAt, endsAt}]。"""
    q = urllib.parse.urlencode({"filter": 'alertname="{}"'.format(ALERT)})
    with urllib.request.urlopen(AM + "/api/v2/alerts?" + q, timeout=15) as resp:
        rows = json.loads(resp.read().decode("utf-8"))
    out = []
    for row in rows or []:
        labels = row.get("labels", {})
        out.append({
            "application": labels.get("application"),
            "instance": labels.get("instance"),
            "state": (row.get("status") or {}).get("state"),
            "startsAt": row.get("startsAt"),
            "endsAt": row.get("endsAt"),
        })
    return out


def sent_instance(app):
    return [a["instance"] for a in am_alerts() if a["application"] == app]


def sink_reply():
    try:
        with urllib.request.urlopen("http://127.0.0.1:{}/".format(SINK_PORT), timeout=2) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001  连接被拒/超时都算"没有"
        return None


def ensure_sink():
    """保证 9099 上是本脚本的接收端（比对应答 pid），并清空落盘。"""
    reply = sink_reply()
    if reply and reply.get("pid"):
        os.kill(int(reply["pid"]), 9)
        time.sleep(1)
    open(SINK_OUT, "w", encoding="utf-8").close()
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "alert-sink.py"),
                             "--port", str(SINK_PORT), "--out", SINK_OUT],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(20):
        reply = sink_reply()
        if reply and reply.get("pid") == proc.pid:
            sink_guard.ensure(SINK_PORT, SINK_OUT, log_hint="sink 的 stdout/stderr 已丢弃", proc=proc)
            own_sink.append(proc.pid)
            return True
        if proc.poll() is not None:
            return False
        time.sleep(0.5)
    return False


def load_records():
    records = []
    try:
        with open(SINK_OUT, encoding="utf-8") as fp:
            for line in fp:
                line = line.strip()
                if line:
                    records.append(json.loads(line))
    except FileNotFoundError:
        pass
    # 哨兵行不能算进「接收到几条/几页」：它是我自己推的，不是链路送来的
    return sink_guard.strip_guard(records)


def pages(records, status, fps=None, since=None):
    """按「这一页属于哪个 application」归类本规则的推送，返回 {app: [ {record, alerts} ]}。

    `fps` / `since` 用来把**本次运行**的告警挑出来：上一轮遗留的解除通知会在
    接收端刚起来的时候补投进来（`receivedAt` 看着很新，`startsAt` 却是上一轮的），
    不筛就会把"上一轮 payment 的解除"当成本轮 order 的解除（这一轮踩了两次）。
    """
    out = {}
    for record in records:
        payload = record.get("payload", {})
        # 负向探针投的告警带着 probe 标签，它们在 resolve_timeout 后也会推一页"解除"，
        # 混进来就会让 E/F/H 看错对象（这一轮第一次跑就红在这）；
        # 真实规则产出的告警没有这个标签，按它把两类分开。
        alerts = [a for a in payload.get("alerts", [])
                  if a.get("labels", {}).get("alertname") == ALERT
                  and a.get("status") == status
                  and "probe" not in a.get("labels", {})
                  and (not fps or a.get("fingerprint") in fps)
                  and (since is None or (_parse_ts(a.get("startsAt")) or since) >= since)]
        if not alerts:
            continue
        app = (payload.get("groupLabels") or {}).get("application")
        out.setdefault(app, []).append({"record": record, "alerts": alerts})
    return out


def _parse_ts(value):
    text = str(value or "").strip()
    if not text or text.startswith("0001-"):
        return None
    text = text.replace("Z", "").replace("z", "")
    for size, fmt in ((len(text), "%Y-%m-%dT%H:%M:%S.%f"), (19, "%Y-%m-%dT%H:%M:%S")):
        try:
            return datetime.strptime(text[:size], fmt)
        except ValueError:
            continue
    return None


def docker(*args):
    return subprocess.run(["docker"] + list(args), capture_output=True, text=True)


def stop_service(container):
    if container in stopped:
        return True
    docker("stop", container)
    # `docker stop` 返回 0 不代表进程真没了：等端点真的不可达（跟 verify-alert-span.py 同一套）
    for _ in range(60):
        st, _body = http("GET", "http://127.0.0.1:{}/actuator/health".format(container_port(container)),
                         timeout=2)
        if st is None or st >= 500:
            stopped.append(container)
            return True
        time.sleep(1)
    stopped.append(container)
    return True


def container_port(container):
    for app, info in TARGETS.items():
        if info["container"] == container:
            return int(info["instance"].split(":")[1])
    return 0


def start_service(container):
    docker("start", container)
    if container in stopped:
        stopped.remove(container)
    port = container_port(container)
    for _ in range(120):
        st, _body = http("GET", "http://127.0.0.1:{}/actuator/health".format(port), timeout=2)
        if st == 200:
            return True
        time.sleep(1)
    return False


def wait_firing(apps, timeout=FIRE_TIMEOUT):
    """等这些 application 在 AM 里都进入 active（firing）。返回 {app: 就位时刻}。"""
    deadline = time.time() + timeout
    seen = {}
    while time.time() < deadline:
        live = {a["application"]: a for a in am_alerts() if a["state"] == "active"}
        for app in apps:
            if app not in seen and app in live:
                seen[app] = time.time()
        if len(seen) == len(apps):
            return seen
        time.sleep(3)
    return seen


def wait_gone(app, timeout=RESOLVE_TIMEOUT):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if app not in [a["application"] for a in am_alerts()]:
            return time.time()
        time.sleep(2)
    return None


def wait_pages(status, expect, timeout=RESOLVE_TIMEOUT, fps=None, since=None):
    """等 9099 上本规则某个状态的推送攒够 expect 页，返回 pages() 的结果。"""
    deadline = time.time() + timeout
    got = {}
    while time.time() < deadline:
        got = pages(load_records(), status, fps=fps, since=since)
        if sum(len(v) for v in got.values()) >= expect:
            return got
        time.sleep(2)
    return got


def check_trigger_side(got):
    """A/B/C：触发侧两页、每页的服务名对、页内不串。"""
    total = sum(len(v) for v in got.values())
    apps = sorted(k for k in got if k)
    if total == 2 and len(got) == 2 and apps == sorted(TARGETS):
        ok("A 两个服务同时宕 → 两页（按 application 分成两组）", "页数 2、组 {}".format(", ".join(apps)))
    else:
        bad("A 两个服务同时宕 → 两页（按 application 分成两组）",
            "拿到 {} 页、组 {}".format(total, apps or "空"))

    names_ok = all(k in TARGETS for k in got) and None not in got
    if names_ok:
        ok("B 每页 groupLabels.application 是真服务名", "、".join(sorted(got)))
    else:
        detail = []
        for k, v in got.items():
            detail.append("组={!r}".format(k))
        bad("B 每页 groupLabels.application 是真服务名", "；".join(detail) or "没有任何组标签")

    problems = []
    for app, items in got.items():
        for page in items:
            for alert in page["alerts"]:
                labels = alert.get("labels", {})
                if labels.get("application") != app:
                    problems.append("{} 页里装了 {}".format(app, labels.get("application")))
                if labels.get("application") not in TARGETS:
                    problems.append("页 {} 的 application={!r}".format(app, labels.get("application")))
                if labels.get("instance") != TARGETS.get(app, {}).get("instance"):
                    problems.append("{} 页的 instance={!r}".format(app, labels.get("instance")))
            if len(page["alerts"]) != 1:
                problems.append("{} 页装了 {} 条".format(app, len(page["alerts"])))
    if not problems:
        ok("C 每页只装自己那条：application/instance 都对得上、不串组")
    else:
        bad("C 每页只装自己那条：application/instance 都对得上、不串组", "；".join(problems))


def check_partial_resolve(got_resolved, expect_gone, still_firing):
    """E/F：先起的那个解除页只装自己，还在响的那个没有任何解除。"""
    gone_page = got_resolved.get(expect_gone) or []
    problems = []
    if len(gone_page) != 1:
        problems.append("{} 的解除页 {} 页".format(expect_gone, len(gone_page)))
    else:
        page = gone_page[0]
        if len(page["alerts"]) != 1:
            problems.append("解除页装了 {} 条".format(len(page["alerts"])))
        for alert in page["alerts"]:
            labels = alert.get("labels", {})
            if labels.get("application") != expect_gone:
                problems.append("解除页里混进了 {}".format(labels.get("application")))
            start, end = _parse_ts(alert.get("startsAt")), _parse_ts(alert.get("endsAt"))
            if not end or end.year < 2000:
                problems.append("endsAt 是空的（{}）".format(alert.get("endsAt")))
            elif not start or end <= start:
                problems.append("endsAt 不晚于 startsAt（{} / {}）".format(alert.get("startsAt"),
                                                                    alert.get("endsAt")))
        if (page["record"].get("payload") or {}).get("status") != "resolved":
            problems.append("记录 status 不是 resolved")
    if not problems:
        ok("E {} 的解除页只装自己一条，endsAt 是真时间".format(expect_gone))
    else:
        bad("E {} 的解除页只装自己一条，endsAt 是真时间".format(expect_gone), "；".join(problems))

    leaked = got_resolved.get(still_firing) or []
    if leaked:
        bad("F 还在响的 {} 没有被推成解除".format(still_firing),
            "收到 {} 页解除".format(len(leaked)))
    else:
        ok("F 还在响的 {} 没有被推成解除".format(still_firing))


def check_final(got_firing, got_resolved):
    """G/H：第二个也解除；两个服务各自一页触发一页解除，没有合并。"""
    page = got_resolved.get("yichen-payment-service") or []
    if len(page) == 1 and len(page[0]["alerts"]) == 1 \
            and page[0]["alerts"][0]["labels"].get("application") == "yichen-payment-service":
        ok("G yichen-payment-service 的解除页也只装自己一条")
    else:
        bad("G yichen-payment-service 的解除页也只装自己一条",
            "{} 页、{} 条".format(len(page), len(page[0]["alerts"]) if page else 0))

    counts = {}
    for status, got in (("firing", got_firing), ("resolved", got_resolved)):
        for app in TARGETS:
            counts[(status, app)] = len(got.get(app) or [])
    want = {("firing", "yichen-order-service"): 1, ("firing", "yichen-payment-service"): 1,
            ("resolved", "yichen-order-service"): 1, ("resolved", "yichen-payment-service"): 1}
    wrong = []
    for key, value in want.items():
        if counts.get(key, 0) != value:
            wrong.append("{} {} 是 {} 页".format(key[1], key[0], counts.get(key, 0)))
    mixed = [app for status, got in (("firing", got_firing), ("resolved", got_resolved))
             for app, items in got.items() for page in items if len(page["alerts"]) > 1]
    if not wrong and not mixed:
        ok("H 两个服务各一页触发一页解除，共四页，没有一页装两个服务")
    else:
        bad("H 两个服务各一页触发一页解除，共四页，没有一页装两个服务",
            "；".join(wrong + ["合并页出现在 {}".format(a) for a in mixed]))


def restore_all():
    for container in list(stopped):
        docker("start", container)
        stopped.remove(container)


def finish():
    restore_all()
    for pid in own_sink:
        try:
            os.kill(int(pid), 9)
        except OSError:
            pass


def negative():
    """负向：把 group_by 收成 [alertname]，两条探针就该并成一页——证明断言盯着分组。"""
    raw = open(AM_CONFIG, "rb").read()
    text = raw.decode("utf-8")
    tight = text.replace("group_by: [alertname, application, instance]", "group_by: [alertname]", 1)
    if tight == text:
        print("[FAIL] 负向：alertmanager.yml 里没找到预期的 group_by 行")
        return 1
    try:
        if not apply_and_check(tight, ["alertname"]):
            print("[FAIL] 负向：group_by 没生效")
            return 1
        open(SINK_OUT, "w", encoding="utf-8").close()
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        # 带一个每次都不同的 probe 标签：标签完全相同的告警会被 AM 当同一条去重，
        # repeat_interval 1h 内不再发通知，第二次跑负向就一页都收不到（这一版踩过）
        probe = {"probe": "neg-" + str(int(time.time()))}
        for app, info in TARGETS.items():
            st, body = http("POST", AM + "/api/v2/alerts", [{
                "labels": dict({"alertname": ALERT, "application": app,
                                "instance": info["instance"], "severity": "critical"}, **probe),
                "annotations": {"summary": info["instance"] + " 已下线"},
                "startsAt": now,
            }])
            if st not in (200, 202):
                print("[FAIL] 负向：探针告警投递失败 {}".format(body))
                return 1
        got = wait_pages("firing", 1, timeout=60)
        total = sum(len(v) for v in got.values())
        if total == 1 and len(got) == 1:
            page = list(got.values())[0][0]
            # 合并之后 groupLabels 里 application 直接没了：两组不共同持有它，
            # 于是群标题变成「application=-」，两条服务混在同一页——这就是 B/H 要红的地方
            if len(page["alerts"]) == 2 and None in got:
                print("[PASS] 负向符合预期：group_by 收成 [alertname] 后两页并成一页（2 条）、"
                      "groupLabels 里 application 也消失了，A/B/H 会红")
                return 0
            print("[FAIL] 负向合了但不是预期形态：{} 条、组 {!r}".format(
                len(page["alerts"]), list(got)[0]))
            return 1
        print("[FAIL] 负向没按预期合并：{} 页、组 {!r}".format(total, sorted(str(k) for k in got)))
        return 1
    finally:
        # 还原也要校验：热加载 200 / 文件字节对，都不等于 AM 内存里换上了
        # （第一百零九轮踩过一次，这一轮 finally 里又踩了一次，所以这里必须查 original）
        if not apply_and_check(raw, ["alertname", "application", "instance"]):
            print("[FAIL] 负向：group_by 没还原回去，需要人工确认")


def am_write(content):
    """原地写（截断同一 inode）：单文件 `:ro` 挂载绑的是 inode，换文件会让容器里的路径失效。"""
    data = content if isinstance(content, bytes) else content.encode("utf-8")
    with open(AM_CONFIG, "r+b") as fp:
        fp.seek(0)
        fp.write(data)
        fp.truncate()


def apply_and_check(content, want, tries=3):
    """写 → 热加载 → 查 original 核对；写和加载之间有时序，读到的可能还是上一版，所以重试。"""
    for _ in range(tries):
        am_write(content)
        if reload_and_check(want):
            return True
        time.sleep(2)
    return False


def curl_reload():
    subprocess.run(["curl", "-s", "-X", "POST", "-o", "/dev/null", "-w", "%{http_code}",
                    AM + "/-/reload"], capture_output=True, text=True)


def reload_and_check(want):
    """热加载后核对解析结果里 group_by 真的是我们要的（热加载 200 不代表内容换上了）。

    `config.original` 是解析后重新序列化的结果：`group_by:` 会展开成逐行 `- xxx`，
    跟你写进去的行内数组长得不一样——按行内数组比会永远不等（这一版第一次跑就红在这）。
    """
    curl_reload()
    time.sleep(2)
    try:
        with urllib.request.urlopen(AM + "/api/v2/status", timeout=15) as resp:
            text = json.loads(resp.read().decode("utf-8")).get("config", {}).get("original", "")
    except Exception:  # noqa: BLE001
        return False
    lines = [ln.strip() for ln in text.splitlines()]
    for idx, line in enumerate(lines):
        if not line.startswith("group_by:"):
            continue
        inline = line[len("group_by:"):].strip()
        if inline.startswith("["):
            items = [x.strip().strip("\"'") for x in inline.strip("[]").split(",") if x.strip()]
        else:
            items = []
            for nxt in lines[idx + 1:]:
                if nxt.startswith("- "):
                    items.append(nxt[2:].strip().strip("\"'"))
                elif nxt:
                    break
        return sorted(items) == sorted(want)
    return False


def main():
    negative_mode = "--negative" in sys.argv
    if not ensure_sink():
        print("[FAIL] 接收端 9099 起不来")
        return 1
    if negative_mode:
        return negative()

    real = {info["instance"] for info in TARGETS.values()}
    left = [a for a in am_alerts() if a["instance"] in real]
    if left:
        print("[FAIL] 跑之前 AM 里还有 {} 条真实实例的 {}，先清干净".format(len(left), ALERT))
        return 1
    for app, info in TARGETS.items():
        if up_value(info["instance"]) != 1:
            print("[FAIL] {} 起跑前 up != 1".format(info["instance"]))
            return 1

    print("[..] 同时停 {} 与 {}".format(*[i["container"] for i in TARGETS.values()]))
    for info in TARGETS.values():
        stop_service(info["container"])
    t_stop = time.time()
    fired = wait_firing(list(TARGETS))
    if len(fired) == len(TARGETS):
        ok("0 两个服务都在 AM 里真响起来了",
           "等了 {} 秒".format(int(max(fired.values()) - t_stop)))
    else:
        bad("0 两个服务都在 AM 里真响起来了", "只响了 {}".format(sorted(fired) or "无"))
        return 1

    since = datetime.fromtimestamp(t_stop - 30, timezone.utc).replace(tzinfo=None)
    got_firing = wait_pages("firing", 2, timeout=120, since=since)
    fps = {a.get("fingerprint") for items in got_firing.values() for page in items
           for a in page["alerts"] if a.get("fingerprint")}
    check_trigger_side(got_firing)

    only, still = "yichen-order-service", "yichen-payment-service"
    print("[..] 只起 {}，{} 继续宕着".format(only, still))
    start_service(TARGETS[only]["container"])
    gone_at = wait_gone(only)
    if gone_at is None:
        bad("D 只起一个：AM 里它消失、另一个还在", "{} 一直没从 AM 消失".format(only))
    else:
        alive = sent_instance(still)
        if alive:
            ok("D 只起一个：AM 里它消失、另一个还在", "{} 仍在 {} 条里".format(still, len(alive)))
        else:
            bad("D 只起一个：AM 里它消失、另一个还在", "{} 也不见了".format(still))

    got_resolved = wait_pages("resolved", 1, timeout=RESOLVE_TIMEOUT, fps=fps, since=since)
    check_partial_resolve(got_resolved, only, still)

    print("[..] 起 {}，等它也解除".format(still))
    start_service(TARGETS[still]["container"])
    wait_gone(still)
    got_resolved = wait_pages("resolved", 2, timeout=RESOLVE_TIMEOUT, fps=fps, since=since)
    got_firing = pages(load_records(), "firing", fps=fps, since=since)
    check_final(got_firing, got_resolved)
    return 0


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        finish()
        passed = sum(1 for r in results if r[0])
        print("\n=== {}/{} 通过 ===".format(passed, len(results)))
        for good, name, detail in results:
            if not good:
                print("  红：{} — {}".format(name, detail))
        sys.exit(code if code else (0 if passed == len(results) else 1))
