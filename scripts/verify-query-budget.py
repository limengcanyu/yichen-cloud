#!/usr/bin/env python3
"""主动查单的时间预算：渠道慢下来之后，一轮还守不守得住 20 秒。

`PaymentQueryRunner` 每 60 秒跑一轮，一轮最多扫 `max-batches × batch-size` = 500 笔。
预算检查原来放在**一批之后**：一批 50 笔 × 每笔按渠道读超时 2 秒 = 100 秒，
而预算是 20 秒——等批末再检查，预算等于不存在。

第五十三轮在 payment 作 Feign 调用方那侧踩过同一个坑（把预算下沉到条目级），
同一轮把僵尸清理也改对了，只有主动查单漏了。这个脚本就是盯它。

四组：
  A 渠道正常（0ms）时一轮把窗口内的单全部扫完
  B 渠道慢（1000ms/笔）时，一轮被预算掐断，不再把 100 笔全跑完
  C 慢渠道下的实际耗时贴着预算，而不是贴着"批大小 × 单笔耗时"
  D 开关恢复 0ms 后耗时立刻回落（证明延迟是现读 Environment 的）

用法：python3 scripts/verify-query-budget.py
前置：全栈已起，payment 已构建到含 POST /internal/payments/query/run 的版本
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

# 窗口是 [now-30min, now-2min]，挪 5 分钟落在中间
SEED_ROWS = 100
SEED_MINUTES_AGO = 5
SLOW_MILLIS = 1000
BUDGET_MILLIS = 20_000
# 预算的宽容度：调度、Feign 之外还有一次 findStaleWaiting 的查询
BUDGET_SLACK_SECONDS = 6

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


def cleanup():
    """返回清掉的行数，同时用于"上次没跑完"的提示"""
    left = int(sql("SELECT COUNT(*) FROM t_payment WHERE payment_no LIKE 'PAY-QB-%';"))
    sql("DELETE FROM t_payment WHERE payment_no LIKE 'PAY-QB-%';")
    return left


def seed():
    sql(
        "SET SESSION cte_max_recursion_depth = {};".format(SEED_ROWS + 1)
        + " INSERT INTO t_payment (id, payment_no, order_no, user_id, amount, status, channel,"
        " create_time, update_time, deleted, version)"
        " WITH RECURSIVE seq AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM seq WHERE n < {})".format(SEED_ROWS)
        + " SELECT 9000000000000000000 + n, CONCAT('PAY-QB-', n), CONCAT('OD-QB-', n), 1, 1.00,"
        " 'WAIT_PAY', 'mock', NOW() - INTERVAL {} MINUTE, NOW(), 0, 0".format(SEED_MINUTES_AGO)
        + " FROM seq;"
    )


def run_one_round():
    """调手动接口跑一轮，返回 (耗时秒, Summary)"""
    t0 = time.time()
    st, body = http(
        "POST",
        PAYMENT + "/internal/payments/query/run",
        headers={"X-Internal-Key": INTERNAL_KEY},
    )
    elapsed = time.time() - t0
    if st != 200:
        raise RuntimeError("手动查单接口返回 {}: {}".format(st, body))
    return elapsed, body["data"]


def main():
    stale = cleanup()
    if stale:
        print("  注意：清掉了上次留下的 {} 笔造数（上一次没跑完？）".format(stale))
    original = read_nacos()
    try:
        return run_checks(original)
    except KeyboardInterrupt:
        print("\n中断，正在清理…")
        return 130
    finally:
        # Nacos 删 dataId 不会给客户端推"清空"，Environment 会留着旧值；
        # 必须显式 publish 回 0，否则后面所有脚本都要陪着等 1 秒/笔
        try:
            current = read_nacos()
            publish_nacos(with_delay(current if current is not None else original or "", 0))
        except Exception as ex:  # noqa: BLE001
            print("恢复延迟开关失败：{}".format(ex))
        cleanup()


def run_checks(original):
    # A 渠道正常：一轮扫完
    publish_nacos(with_delay(original or "", 0))
    time.sleep(2)
    seed()
    total = sql("SELECT COUNT(*) FROM t_payment WHERE payment_no LIKE 'PAY-QB-%';")
    check("A 造了 {} 笔窗口内待查单".format(SEED_ROWS), total == str(SEED_ROWS), "实际 {}".format(total))

    fast_elapsed, fast = run_one_round()
    check(
        "B 渠道正常时一轮扫完",
        fast["scanned"] >= 90 and not fast["truncated"],
        "扫描={} 补单={} 截断={} 耗时={:.1f}s".format(fast["scanned"], fast["paid"], fast["truncated"], fast_elapsed),
    )

    # 上面那一轮把渠道侧没交易的单问了一遍，状态不变，还是 WAIT_PAY，可以继续用
    publish_nacos(with_delay(original or "", SLOW_MILLIS))
    time.sleep(2)
    slow_elapsed, slow = run_one_round()
    check(
        "C 渠道慢时被预算掐断",
        slow["truncated"] is True,
        "扫描={} 截断={} 耗时={:.1f}s".format(slow["scanned"], slow["truncated"], slow_elapsed),
    )
    check(
        "D 慢渠道下耗时贴着预算，不是贴着批大小",
        slow_elapsed <= BUDGET_MILLIS / 1000.0 + BUDGET_SLACK_SECONDS,
        "耗时={:.1f}s，预算={}s，批大小 50 笔 × {}ms/笔按批末检查会是 {:.0f}s".format(
            slow_elapsed, BUDGET_MILLIS // 1000, SLOW_MILLIS, 50 * SLOW_MILLIS / 1000.0
        ),
    )
    check(
        "E 慢渠道下没把整批跑完",
        slow["scanned"] < SEED_ROWS,
        "扫描={}，总共 {} 笔".format(slow["scanned"], SEED_ROWS),
    )

    # 恢复 0ms，耗时必须立刻回落——证明 Environment 是每请求现读的，不是启动时缓存
    publish_nacos(with_delay(original or "", 0))
    time.sleep(2)
    back_elapsed, back = run_one_round()
    check(
        "F 开关恢复后耗时回落",
        back_elapsed < 5,
        "耗时={:.1f}s（慢渠道时 {:.1f}s）".format(back_elapsed, slow_elapsed),
    )

    return 1 if failed else 0


if __name__ == "__main__":
    import signal

    # CI 超时、timeout 命令发的都是 SIGTERM；不转成 KeyboardInterrupt，finally 不会跑，
    # 100 笔造数和 1 秒/笔的延迟开关都会留在环境里
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    code = main()
    print("\n结果: {} 通过 / {} 失败".format(passed, failed))
    sys.exit(code)