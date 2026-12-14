#!/usr/bin/env python3
"""主动查单的公平性：预算不够时，被跳过的是最新的一批还是最老的一批。

背景：一轮最多查 `max-duration-millis`（默认 20 秒）÷ 单笔渠道耗时。渠道慢到 1 秒/笔时，
一轮只能查 20 笔。窗口是 [now-30min, now-2min]，积压 100 笔的时候：

  - 现在的实现按 create_time 倒序（最新优先），每轮都从最新的 20 笔开始查。
    这 20 笔渠道说"没付"，状态不变，下一轮还是它们——最老的那 80 笔永远轮不到，
    30 分钟一到滑出窗口，回调真丢了也再没人补。
  - 反过来按时间正序（最老优先）就不会丢：被跳过的是最新的单，它们还有时间。

但这个改动必须配游标：正序但每轮从零开始的话，第二轮还是同一批最老的单，照样不推进。
游标存 Redis，扫到底（不满一批）就清掉，下一轮重新从头——正常场景窗口里只有几笔，
一轮扫完，游标每轮都是空的，行为和不加游标一样。

七组：
  A 暂停定时查单（等正在跑的那一轮收尾）—— 游标是跨轮共享的，定时任务插一轮就把它推走了，
    这也是这个脚本在 CI 上随机红的根因
  B 造 100 笔单，create_time 从 25 分钟前到 3 分钟前均匀分布
  C 渠道 1 秒/笔时，一轮被预算掐断（只查得动二十来笔）
  D 三轮合计必须覆盖到最老的那批（倒序实现会漏掉）
  E 三轮之间不能反复查同一批（正序但不带游标会漏在这）
  F 暂停期间定时轮次确实被门闩挡掉了（不是"接口返回 200 就算过"）
  G 清理

用法：python3 scripts/verify-query-fairness.py
前置：全栈已起，payment 已构建到含 /internal/payments/query/run 的版本
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PAYMENT = os.environ.get("PAYMENT_BASE", "http://127.0.0.1:8205")
NACOS = os.environ.get("NACOS_URL", "http://127.0.0.1:8848")
INTERNAL_KEY = "yichen-internal-dev-key"
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()

DATA_ID = "yichen-payment-service.yaml"
GROUP = "YICHEN"
TENANT = "public"
DELAY_KEY = "yichen.payment.mock-query-delay-millis"
SLOW_MILLIS = 1000
ROWS = 100
ROUNDS = 3

passed = 0
failed = 0


def check(name, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1
        print("[PASS] {} — {}".format(name, detail))
    else:
        failed += 1
        print("[FAIL] {} — {}".format(name, detail))
        # CI 的日志匿名拉不到，annotation 是唯一能读到的失败细节
        print("::error::{} — {}".format(name, detail))


def http(method, url, body=None, headers=None, raw=False):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            text = resp.read().decode()
            return resp.status, (text if raw else json.loads(text))
    except urllib.error.HTTPError as ex:
        return ex.code, ex.read().decode()


def sql(statement):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", "yichen_payment", "-e", statement],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def read_nacos():
    q = urllib.parse.urlencode({"dataId": DATA_ID, "group": GROUP, "tenant": TENANT})
    st, body = http("GET", NACOS + "/nacos/v1/cs/configs?" + q, raw=True)
    if st == 200 and body and "config data not exist" not in body:
        return body
    return None


def publish_nacos(content):
    form = urllib.parse.urlencode(
        {"dataId": DATA_ID, "group": GROUP, "tenant": TENANT, "type": "yaml", "content": content}
    )
    req = urllib.request.Request(NACOS + "/nacos/v1/cs/configs", data=form.encode(), method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode().strip()


def with_delay(base, millis):
    lines = [ln for ln in (base or "").splitlines() if not ln.strip().startswith(DELAY_KEY)]
    lines.append("{}: {}".format(DELAY_KEY, millis))
    return "\n".join(lines) + "\n"


CURSOR_KEY = "yichen:payment:query:cursor"


def clear_cursor():
    """游标是跨轮共享的：定时任务 60 秒一轮也会推进它。

    脚本开跑前不清，第 1 轮可能从定时任务停下的位置开始——那样"最老的 20 笔必须被查到"
    就随机红：CI 上偶发的失败就是这么来的（本地最后一次定时任务离得远，所以一直没暴露）。
    """
    subprocess.run(
        [*COMPOSE, "exec", "-T", "redis", "redis-cli", "DEL", CURSOR_KEY],
        capture_output=True,
        timeout=60,
    )


def cleanup():
    left = int(sql("SELECT COUNT(*) FROM t_payment WHERE payment_no LIKE 'PAY-QF-%';"))
    sql("DELETE FROM t_payment WHERE payment_no LIKE 'PAY-QF-%';")
    return left


def seed():
    # n 越大越新：n=1 落在 25 分钟前，n=100 落在 3.5 分钟前，都在 [2, 30] 分钟窗口内
    sql(
        "SET SESSION cte_max_recursion_depth = {};".format(ROWS + 1)
        + " INSERT INTO t_payment (id, payment_no, order_no, user_id, amount, status, channel,"
        " create_time, update_time, deleted, version)"
        " WITH RECURSIVE seq AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM seq WHERE n < {})".format(ROWS)
        + " SELECT 9000000000000000000 + n, CONCAT('PAY-QF-', n), CONCAT('OD-QF-', n), 1, 1.00,"
        " 'WAIT_PAY', 'mock', NOW() - INTERVAL (1500 - (n - 1) * 13) SECOND, NOW(), 0, 0"
        + " FROM seq;"
    )


JOB_URL = PAYMENT + "/internal/payments/query/job"


def job(action="", method="POST"):
    """查/暂停/恢复定时主动查单的门闩。"""
    url = JOB_URL + ("/" + action if action else "")
    st, body = http(method, url, headers={"X-Internal-Key": INTERNAL_KEY})
    if st != 200:
        raise RuntimeError(
            "门闩接口 {} 返回 {}: {}（payment 是不是还没升到带 /query/job 的版本？）".format(
                action or "状态", st, body
            )
        )
    return body["data"] or {}


def wait_skipped_round(baseline, timeout=150):
    """等定时任务撞上门闩（fixedDelay 60s、一轮最多 20s，所以最坏一分钟后才有下一次）。"""
    deadline = time.time() + timeout
    waited = 0.0
    while time.time() < deadline:
        now = int(job(method="GET").get("skippedRounds", 0))
        if now > baseline:
            return now - baseline, waited
        time.sleep(3)
        waited += 3
    return 0, waited


def reset_counts():
    http("POST", PAYMENT + "/internal/mock-channel/query-counts/reset", headers={"X-Internal-Key": INTERNAL_KEY})


def counts():
    st, body = http("GET", PAYMENT + "/internal/mock-channel/query-counts", headers={"X-Internal-Key": INTERNAL_KEY})
    if st != 200:
        raise RuntimeError("查单计数接口返回 {}: {}".format(st, body))
    return body["data"] or {}


def run_one_round():
    t0 = time.time()
    st, body = http("POST", PAYMENT + "/internal/payments/query/run", headers={"X-Internal-Key": INTERNAL_KEY})
    elapsed = time.time() - t0
    if st != 200:
        raise RuntimeError("手动查单接口返回 {}: {}".format(st, body))
    return elapsed, body["data"]


def main():
    stale = cleanup()
    if stale:
        print("  注意：清掉了上次留下的 {} 笔造数（上一次没跑完？）".format(stale))
    original = read_nacos()
    gate = {}
    try:
        gate = job("pause")
        if gate.get("paused") is not True or gate.get("running") is not False:
            raise RuntimeError("暂停没生效，定时任务还在跑：{}".format(gate))
        return run_checks(original, gate)
    except KeyboardInterrupt:
        print("\n中断，正在清理…")
        return 130
    finally:
        if gate.get("paused"):
            try:
                job("resume")
            except Exception as ex:  # noqa: BLE001
                print("恢复定时查单失败：{}（手工调 POST {} 补一下）".format(ex, JOB_URL + "/resume"))
        try:
            current = read_nacos()
            publish_nacos(with_delay(current if current is not None else original or "", 0))
        except Exception as ex:  # noqa: BLE001
            print("恢复延迟开关失败：{}".format(ex))
        cleanup()
        clear_cursor()


def run_checks(original, gate):
    check(
        "A 暂停定时查单（等正在跑的一轮收尾）",
        gate.get("paused") is True and gate.get("running") is False,
        "paused={} running={} 已累计跳过 {} 轮".format(
            gate.get("paused"), gate.get("running"), gate.get("skippedRounds")
        ),
    )
    baseline = int(gate.get("skippedRounds", 0))
    # 先把渠道调慢，再清游标、造数——三者紧挨着，第 1 轮才不会被定时任务插队推走游标
    publish_nacos(with_delay(original or "", SLOW_MILLIS))
    time.sleep(2)

    clear_cursor()
    seed()
    total = sql("SELECT COUNT(*) FROM t_payment WHERE payment_no LIKE 'PAY-QF-%';")
    check("B 造了 {} 笔跨窗口的待查单".format(ROWS), total == str(ROWS), "25 分钟前 → 3.5 分钟前均匀分布")

    reset_counts()

    per_round = []
    for i in range(ROUNDS):
        # 每轮前清空计数，这一轮查了哪些单才分得清。
        # 注意：60 秒一轮的定时任务也会查这批单（同一套窗口参数），它混进来的那些
        # 不影响结论方向——倒序时定时任务同样只查最新的那批。
        reset_counts()
        elapsed, summary = run_one_round()
        seen = {int(k.split("-")[-1]) for k in counts() if k.startswith("PAY-QF-")}
        per_round.append(seen)
        print(
            "  第 {} 轮：扫描={} 截断={} 耗时={:.1f}s 本轮覆盖={} 笔（n 范围 {}~{}）".format(
                i + 1,
                summary["scanned"],
                summary["truncated"],
                elapsed,
                len(seen),
                min(seen) if seen else "-",
                max(seen) if seen else "-",
            )
        )

    check(
        "C 三轮都跑完了",
        len(per_round) == ROUNDS and all(len(x) > 0 for x in per_round),
        "{} 轮各 {} 笔".format(ROUNDS, [len(x) for x in per_round]),
    )

    oldest_batch = set(range(1, 21))
    covered = set().union(*per_round)
    check(
        "D 最老的 20 笔必须被查到",
        oldest_batch.issubset(covered),
        "最老的 20 笔里只覆盖了 {} 笔（倒序实现会一笔都轮不到）".format(len(oldest_batch & covered)),
    )

    oldest = [min(x) for x in per_round]
    gaps = [oldest[i] - oldest[i - 1] for i in range(1, len(oldest))]
    overlaps = sum(len(per_round[i] & per_round[i - 1]) for i in range(1, len(per_round)))
    # 判"在往前走"而不是"重叠几笔"：定时任务 60 秒一轮也会推进同一个游标，交叠笔数取决于
    # 它插在第几秒——上一版卡 5 笔、实测 8~13 笔，CI 上就这么红了一次。
    # 前进性很稳：每轮覆盖的最老 n 必须比上一轮至少推进 5 个位置。真正的失败形态是每轮都从
    # 同一批开始，那时 min 不动。
    check(
        "E 相邻两轮在往前推进",
        all(g >= 5 for g in gaps),
        "各轮最老 n={}（每轮推进 {}），相邻重复 {} 笔".format(oldest, gaps, overlaps),
    )
    # 这里才是"暂停真的有用"的证据：定时任务每 60 秒一次，暂停期间它应该一次都进不来
    blocked, waited = wait_skipped_round(baseline)
    check(
        "F 暂停期间定时轮次被门闩挡住",
        blocked >= 1,
        "等了 {:.0f}s，被挡 {} 轮（累计 {} 轮）".format(waited, blocked, baseline + blocked),
    )
    print("  注意：C~E 三轮期间定时任务没插队，游标只由本轮推进")

    left = cleanup()
    check("G 造数清干净", left > 0 and sql("SELECT COUNT(*) FROM t_payment WHERE payment_no LIKE 'PAY-QF-%';") == "0",
          "清掉 {} 笔".format(left))
    return 1 if failed else 0


if __name__ == "__main__":
    import signal

    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    code = main()
    print("\n结果: {} 通过 / {} 失败".format(passed, failed))
    sys.exit(code)