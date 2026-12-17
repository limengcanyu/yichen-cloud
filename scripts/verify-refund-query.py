#!/usr/bin/env python3
"""退款自动查单：渠道只会给两种确定答案，其余一律不许猜。

`UNKNOWN`（渠道超时、不知道钱退没退）原来是死胡同：自动重试不捞它，`execute` 拒绝它，
只能等人去渠道后台看一眼再手工 resolve。付款侧早就靠 `PaymentQueryRunner` 主动问渠道了，
退款侧一直没有，因为 `RefundGateway.refund` 是 void——渠道连流水号都没回过我们。

这个脚本造四笔 `UNKNOWN`，让渠道分别回「成功（金额对得上）」「明确失败」「查不到」「成功但金额不一致」，
然后跑一轮，逐笔核对落点：

- 成功且金额对得上 -> REFUNDED（带退款时间、带自动查单说明）
- 明确失败        -> FAILED（不写退款时间：钱没动）
- 查不到          -> 保持 UNKNOWN（凭"查不到"判"没退"就是重复退款）
- 金额不一致      -> 保持 UNKNOWN（宁可不动）

同时核对两件容易被忽略的事：
1. 指标真的跟着库走（造完数 gauge 要涨，跑完要落）；
2. 定性为 FAILED 不会减少悬单数——它只是把"不知道"变成"知道没退"，仍然要人重开。

用法：
    python3 scripts/verify-refund-query.py
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

PAYMENT = os.environ.get("PAYMENT_URL", "http://127.0.0.1:8205")
PROM = os.environ.get("PROM_URL", "http://127.0.0.1:9090")
COMPOSE = ("docker", "compose", "-f", "deploy/docker-compose.yml")
INTERNAL_KEY = "yichen-internal-dev-key"
PREFIX = "RVQ-"
BASE_ID = 914000000000000000
APPLICATION = "yichen-payment-service"
GAUGE_WAIT_SECONDS = 90

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


def http(method, url, body=None, headers=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode() or "{}"
            return resp.status, json.loads(text)
    except urllib.error.HTTPError as ex:
        try:
            return ex.code, json.loads(ex.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            return ex.code, {}
    except Exception:  # noqa: BLE001
        return 0, {}


def internal(method, path, timeout=120):
    return http(method, PAYMENT + path, headers={"X-Internal-Key": INTERNAL_KEY}, timeout=timeout)


def sql(statement):
    r = subprocess.run(
        [
            *COMPOSE,
            "exec",
            "-T",
            "mysql",
            "mysql",
            "--default-character-set=utf8mb4",
            "-uroot",
            "-pyichen123456",
            "-N",
            "-B",
            "yichen_payment",
            "-e",
            statement,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def cleanup():
    sql("DELETE FROM t_refund WHERE refund_no LIKE '{}%';".format(PREFIX))


def seed():
    """四笔 UNKNOWN，update_time 都在「至少悬了 7 分钟」以外，越过 min-age-minutes=5"""
    cleanup()
    rows = [
        (1, "399.00", 10),
        (2, "399.00", 9),
        (3, "399.00", 8),
        (4, "399.00", 7),
    ]
    values = ",\n".join(
        (
            "({}, '{}{}-{}', 'OD-{}{}', 'PAY-{}{}', {}, 'UNKNOWN', '验证自动查单', 1,"
            " '渠道超时 5000 毫秒', NULL, NULL, NOW() - INTERVAL {} MINUTE, NOW() - INTERVAL {} MINUTE, 0, 0)"
        ).format(
            BASE_ID + idx,
            PREFIX,
            "RUN",
            idx,
            PREFIX,
            idx,
            PREFIX,
            idx,
            amount,
            minutes + 1,
            minutes,
        )
        for idx, amount, minutes in rows
    )
    sql(
        "INSERT INTO t_refund (id, refund_no, order_no, payment_no, amount, status, reason,"
        " attempts, fail_reason, refund_time, executing_until, create_time, update_time, deleted, version)"
        " VALUES\n" + values + ";"
    )


def refund_no(idx):
    return "{}{}-{}".format(PREFIX, "RUN", idx)


def refund_row(idx):
    """空值用 '-' 占位：mysql -N -B 的输出行尾空字段会被 strip() 剪掉，用空串会少一列"""
    out = sql(
        "SELECT status, IFNULL(fail_reason, '-'), IFNULL(refund_time, '-')"
        " FROM t_refund WHERE refund_no='{}';".format(refund_no(idx))
    )
    return out.split("\t") if out else []


def seed_channel(idx, amount, success):
    st, body = internal(
        "POST",
        "/internal/mock-channel/refund-trades/{}?amount={}&success={}".format(
            refund_no(idx), amount, "true" if success else "false"
        ),
    )
    if st != 200:
        raise RuntimeError("渠道结论注入失败 status={} body={}".format(st, body))


def query_gauge():
    q = urllib.parse.urlencode({"query": 'yichen_payment_refund_unsettled{{application="{}"}}'.format(APPLICATION)})
    st, body = http("GET", PROM + "/api/v1/query?" + q, timeout=30)
    if st != 200:
        return None
    data = (body.get("data") or {}).get("result") or []
    if not data:
        return None
    return float(data[0]["value"][1])


def query_counter(result_tag):
    q = urllib.parse.urlencode(
        {
            "query": 'sum(yichen_payment_refund_query_total{{application="{}",result="{}"}})'.format(
                APPLICATION, result_tag
            )
        }
    )
    st, body = http("GET", PROM + "/api/v1/query?" + q, timeout=30)
    if st != 200:
        return None
    data = (body.get("data") or {}).get("result") or []
    if not data:
        return 0.0
    return float(data[0]["value"][1])


def wait_counter(tag, target, timeout=GAUGE_WAIT_SECONDS):
    """等计数器涨到目标。Prometheus 15 秒抓一次，跑完立刻读读到的是上一轮的值"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = query_counter(tag)
        if last is not None and last >= target - 0.001:
            return last
        time.sleep(3)
    return last


def wait_gauge(target, timeout=GAUGE_WAIT_SECONDS):
    """等 gauge 落到目标值。指标 30 秒刷一次，这里给足余量"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = query_gauge()
        if last is not None and abs(last - target) < 0.001:
            return last
        time.sleep(3)
    return last


def run_once():
    st, body = internal("POST", "/internal/refunds/query/run")
    if st != 200:
        return None, body
    return body.get("data") or {}, body


def main():
    print("[A] 环境就绪：查单接口在，指标读得到")
    st, body = internal("POST", "/internal/refunds/query/run")
    if st != 200:
        bad("A 查单接口可用", "HTTP {} body={}".format(st, body))
        return finish()
    # 基线取库不取指标：服务刚起来时 gauge 还没刷过（初值是 0），拿它当基线会把后面的
    # 每一步都算错。库是事实，指标是投影，所以先用库定基线，再等指标追上它。
    baseline = int(sql("SELECT COUNT(*) FROM t_refund WHERE status IN ('UNKNOWN','FAILED');") or 0)
    settled = wait_gauge(baseline)
    if settled is None or abs(settled - baseline) > 0.001:
        bad("A 指标与库一致", "库里悬单={} 指标={}".format(baseline, settled))
        return finish()
    ok("A 查单接口可用", "库里悬单={}，指标一致".format(baseline))

    try:
        print("\n[B] 造四笔 UNKNOWN：成功 / 明确失败 / 查不到 / 金额不一致")
        tags = ("refunded", "failed", "not_found", "amount_mismatch")
        counter_base = {tag: (query_counter(tag) or 0.0) for tag in tags}
        seed()
        seed_channel(1, "399.00", True)
        seed_channel(2, "399.00", False)
        # 3 号不注入：渠道那边压根没有这笔
        seed_channel(4, "9.99", True)
        total = sql("SELECT COUNT(*) FROM t_refund WHERE refund_no LIKE '{}%';".format(PREFIX))
        if total == "4":
            ok("B 造数到位", "4 笔 UNKNOWN，渠道结论已注入 3 笔")
        else:
            bad("B 造数到位", "库里只有 {} 笔".format(total))

        after_seed = wait_gauge(baseline + 4)
        if after_seed is not None and abs(after_seed - (baseline + 4)) < 0.001:
            ok("B 指标跟着库走", "{} -> {}".format(int(baseline), int(after_seed)))
        else:
            bad("B 指标跟着库走", "期望 {} 实际 {}（指标没跟上库里的行数）".format(int(baseline + 4), after_seed))

        print("\n[C] 跑一轮查单")
        summary, raw = run_once()
        if summary is None:
            bad("C 查单跑通", str(raw))
            return finish()
        # 库里可能还有历史悬单一起被扫到（它们的渠道账本早没了，只会落在 notFound），
        # 所以这里只约束"我这四笔各自的分支"：成功 1、失败 1、零异常，扫到的不少于 4 笔
        first_scanned = int(summary.get("scanned") or 0)
        if (
            summary.get("refunded") == 1
            and summary.get("failed") == 1
            and summary.get("errors") == 0
            and first_scanned >= 4
            and (summary.get("notFound") or 0) >= 1
        ):
            ok("C 一轮扫描、各落各的", str(summary))
        else:
            bad("C 一轮扫描、各落各的", "原始={}".format(summary))

        print("\n[D] 渠道确认成功且金额对得上 -> REFUNDED")
        row = refund_row(1)
        if len(row) == 3 and row[0] == "REFUNDED" and row[2] != "-" and "自动查单" in row[1]:
            ok("D 自动落成已退", "状态=REFUNDED 退款时间={} 说明={}".format(row[2], row[1][:40]))
        else:
            bad("D 自动落成已退", "行={}".format(row))

        print("\n[E] 渠道查不到 -> 保持 UNKNOWN（不许猜）")
        row = refund_row(3)
        if len(row) == 3 and row[0] == "UNKNOWN":
            ok("E 查不到就不动", "状态仍是 UNKNOWN，说明={}".format(row[1][:40]))
        else:
            bad("E 查不到就不动", "行={}".format(row))

        print("\n[F] 渠道明确说失败 -> FAILED，且不写退款时间")
        row = refund_row(2)
        if len(row) == 3 and row[0] == "FAILED" and row[2] == "-" and "自动查单" in row[1]:
            ok("F 自动落成失败", "状态=FAILED 无退款时间，说明={}".format(row[1][:40]))
        else:
            bad("F 自动落成失败", "行={}".format(row))

        print("\n[G] 渠道金额与退款单不一致 -> 保持 UNKNOWN")
        row = refund_row(4)
        if len(row) == 3 and row[0] == "UNKNOWN":
            ok("G 金额不一致就不动", "状态仍是 UNKNOWN，说明={}".format(row[1][:40]))
        else:
            bad("G 金额不一致就不动", "行={} —— 按错金额落定了".format(row))

        print("\n[H] 指标分布对得上")
        wrong = []
        for tag in tags:
            value = wait_counter(tag, counter_base[tag] + 1)
            if value is None:
                wrong.append("{} 读不到".format(tag))
                continue
            # 定时任务（120 秒一轮）可能在这个窗口里也跑了一轮，所以用"至少加一"：
            # 这一项要证明的是每条分支各自记在自己的 tag 上，不是精确计数
            if value < counter_base[tag] + 1 - 0.001:
                wrong.append("{} 期望至少 {} 实际 {}".format(tag, counter_base[tag] + 1, value))
        if not wrong:
            ok("H 指标分布各加一", "refunded/failed/not_found/amount_mismatch 各 1")
        else:
            bad("H 指标分布各加一", "；".join(wrong))

        print("\n[I] 悬单数只减一：定性为失败仍然是悬单")
        landed = wait_gauge(baseline + 3)
        if landed is not None and abs(landed - (baseline + 3)) < 0.001:
            ok("I 悬单数回落一位", "{} -> {}（FAILED 仍计入悬单，只有真退成的少一笔）".format(
                int(baseline + 4), int(landed)))
        else:
            bad("I 悬单数回落一位", "期望 {} 实际 {}".format(int(baseline + 3), landed))

        print("\n[J] 再跑一轮：已经定性的单不再被扫")
        summary, raw = run_once()
        if summary is None:
            bad("J 已定性的单退出扫描集", str(raw))
        else:
            second_scanned = int(summary.get("scanned") or 0)
            if (
                summary.get("refunded") == 0
                and summary.get("failed") == 0
                and summary.get("errors") == 0
                and second_scanned == first_scanned - 2
            ):
                ok(
                    "J 已定性的单退出扫描集",
                    "第一轮 {} 笔 -> 第二轮 {} 笔（定性过的两笔不再被扫）".format(first_scanned, second_scanned),
                )
            else:
                bad("J 已定性的单退出扫描集", "第一轮 {} 笔，第二轮 summary={}".format(first_scanned, summary))
    finally:
        print("\n[K] 收尾：删掉本次造的行，悬单数回到基线")
        cleanup()
        back = wait_gauge(baseline)
        if back is not None and abs(back - baseline) < 0.001:
            ok("K 自造的数据自己清干净", "悬单数回到 {}".format(int(baseline)))
        else:
            bad("K 自造的数据自己清干净", "期望 {} 实际 {}".format(int(baseline), back))
    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print("::error::脚本异常: {}".format(exc))
        raise
