#!/usr/bin/env python3
"""僵尸单清理的公平性：队头堆满"清不动"的单时，排在后面的真僵尸还能不能轮到。

第六十轮在主动查单上撞到过同一个毛病——一轮有容量上限，队列又在队头反复扫，
后面的永远摸不到。清理任务这里更严重：它不是"慢"，是**原地踏步**。每轮都从 id=0
开始捞同一批，只要那批单全是"清不动"的（订单还在等付款、或者已付却挂着 WAIT_PAY），
排在后面的真僵尸一条也清不掉，多久都不会变。

清理任务的容量是 max-batches × batch-size（默认 5×100=500）。真要按默认值复现，
得造 500 条"订单还在等付款"的单——每一条都得是一个真实存在的在途订单
（支付单有 uk_order_status(order_no, status) 唯一约束，不能共用订单号），
下单 500 次光建单就要好几分钟。

第六十一轮给手动触发接口加了 batchSize 参数，把一轮压到 2×5=10 条，
10 个在途订单就够了：

    10 条堵路单（订单 PENDING_PAYMENT，谁都不许动）
                  ← 一轮容量刚好 10，全被它们吃掉
      3 条真僵尸（订单号不存在，该清）

改后：第一轮游标停在堵路单末尾，第二轮从那儿接着扫，3 条僵尸全清掉。
改前：第二轮又从 id=0 开始，还是那 10 条，3 条僵尸永远清不掉。

<b>为什么要用 minAgeMinutes=-1</b>：定时任务每 300 秒跑一次、窗口是 60 分钟，
造出来的数据一律是"刚建的"，它扫不到——否则脚本刚插完真僵尸，定时任务就抢先关了，
"第二轮才该清掉"这个观察点就不存在了。

用法：
    python3 scripts/verify-zombie-fairness.py
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8088")
PAYMENT = os.environ.get("PAYMENT_URL", "http://127.0.0.1:8205")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()
PRODUCT_ID = 1001
INTERNAL_KEY = "yichen-internal-dev-key"
START_STOCK = 60

# 一轮的容量 = MAX_BATCHES × BATCH_SIZE = 10，堵路单正好占满
MAX_BATCHES = 2
BATCH_SIZE = 5
BLOCKER_COUNT = MAX_BATCHES * BATCH_SIZE
ZOMBIE_COUNT = 3

# 环境里本来就有的 WAIT_PAY 单会被"挪到未来"藏起来，收尾时按这张表恢复。
# 不这么做，前面步骤留下的待支付单一律落进 minAgeMinutes=-1 的窗口，把一轮 10 条的容量吃光，
# 于是第 2 轮还是扫它们，断言"摸到真僵尸"必然红——本地干净、CI 上红就是这么来的。
BACKUP_TABLE = "t_payment_ctime_bak_zf"

# 造数统一前缀，收尾时按它清
TAG = "ZF" + str(int(time.time()))[-8:]
ZOMBIE_ORDER_PREFIX = "OD-" + TAG + "-MISSING-"

results = []

# 造出来的堵路单是从真实下单来的，订单号由订单服务生成、带不上 TAG，
# 只能把 paymentNo 记下来按它删——否则跑几次就在库里留一堆老 WAIT_PAY，下次跑先扫到它们
CREATED = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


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


def redis(*args):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "redis", "redis-cli", *args],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return r.stdout.strip()


def http(method, url, token=None, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except Exception:  # noqa: BLE001
        return 0, {}


def login():
    st, body = http("POST", GATEWAY + "/api/auth/login", body={"username": "admin", "password": "admin123"})
    if st != 200:
        print("登录失败 status={}".format(st))
        sys.exit(1)
    return body["data"]["accessToken"]


def place(token, tag):
    st, body = http(
        "POST",
        GATEWAY + "/api/orders",
        token=token,
        body={"items": [{"productId": PRODUCT_ID, "quantity": 1}]},
        headers={"X-Idempotency-Key": "{}-{}".format(TAG, tag)},
    )
    if st != 200:
        return None, None
    data = body.get("data", {})
    return data.get("orderNo"), data.get("paymentNo")


def trigger_cleanup(min_age):
    """一轮清理。batchSize 压到 5，这样才能用小数据复现队头堵塞"""
    url = "{}/internal/payments/zombies/cleanup?minAgeMinutes={}&maxBatches={}&batchSize={}".format(
        PAYMENT, min_age, MAX_BATCHES, BATCH_SIZE
    )
    st, body = http("POST", url, headers={"X-Internal-Key": INTERNAL_KEY})
    if st != 200:
        return None
    return body.get("data", {})


def payment_status(payment_no):
    rows = sql("yichen_payment", "select status from t_payment where payment_no='{}';".format(payment_no))
    return rows.split("\t")[0] if rows else None


def order_status(order_no):
    rows = sql("yichen_order", "select status from t_order where order_no='{}';".format(order_no))
    return rows.split("\t")[0] if rows else None


def reset_stock():
    sql("yichen_inventory", "update t_inventory set available = {} where product_id = {};".format(START_STOCK, PRODUCT_ID))
    redis("DEL", "yichen:inventory:{}".format(PRODUCT_ID))


def wait_ready(token):
    """探针：一直下单到下出一条能查到 PENDING_PAYMENT 的单为止。

    返回 (打通的订单号, 期间所有成功下单的 (orderNo, paymentNo))。后者必须一并返回——
    前几次 place 可能下单成功但订单状态还没落到库里，那些单会留下 WAIT_PAY 的支付单，
    create_time 比堵路单更早，第一轮就会先扫到它们、白占配额（CI 上服务刚起时尤其容易）。
    """
    created = []
    for i in range(15):
        no, pay = place(token, "probe-{}".format(i))
        if no and pay:
            created.append((no, pay))
            if order_status(no) == "PENDING_PAYMENT":
                return no, created
        time.sleep(6)
    return None, created


def seed_zombies():
    """插 3 条订单号不存在的支付单：订单服务会回 MISSING，属于"该清"的那种"""
    base = sql("yichen_payment", "select coalesce(max(id), 0) from t_payment;") or "0"
    base = int(base)
    values = []
    for i in range(1, ZOMBIE_COUNT + 1):
        values.append(
            "({}, 'PAY{}-Z{}', '{}{}', 1, 99.00, 'WAIT_PAY', NULL, 'mock', NULL, "
            "now() - interval 60 second, now(), 0)".format(
                base + i, TAG, i, ZOMBIE_ORDER_PREFIX, i
            )
        )
    sql(
        "yichen_payment",
        "insert into t_payment (id, payment_no, order_no, user_id, amount, status, pay_time, "
        "channel, channel_trade_no, create_time, update_time, deleted) values " + ", ".join(values) + ";",
    )
    return ["PAY{}-Z{}".format(TAG, i) for i in range(1, ZOMBIE_COUNT + 1)]


def hide_env_wait_pay():
    """把环境里已存在的 WAIT_PAY 单挪到 2 天后，出掉所有 min-age 窗口。返回遮蔽条数"""
    sql("yichen_payment", "DROP TABLE IF EXISTS {};".format(BACKUP_TABLE))
    sql(
        "yichen_payment",
        "CREATE TABLE {} AS SELECT id, create_time FROM t_payment WHERE status='WAIT_PAY';".format(BACKUP_TABLE),
    )
    hidden = int(sql("yichen_payment", "SELECT COUNT(*) FROM {};".format(BACKUP_TABLE)) or 0)
    sql(
        "yichen_payment",
        "UPDATE t_payment p JOIN {b} b ON p.id = b.id SET p.create_time = DATE_ADD(NOW(), INTERVAL 2 DAY);".format(
            b=BACKUP_TABLE
        ),
    )
    return hidden


def restore_env_wait_pay():
    """把藏起来的还原回去。中途失败也要跑——不还原等于改了别人的数据"""
    sql(
        "yichen_payment",
        "UPDATE t_payment p JOIN {b} b ON p.id = b.id SET p.create_time = b.create_time;".format(b=BACKUP_TABLE),
    )
    sql("yichen_payment", "DROP TABLE IF EXISTS {};".format(BACKUP_TABLE))


def cleanup():
    """把自己造的数据都清掉，跑第二遍时不受干扰"""
    try:
        sql(
            "yichen_payment",
            "delete from t_payment_status_log where payment_no like 'PAY{}-Z%';".format(TAG),
        )
        sql("yichen_payment", "delete from t_payment where payment_no like 'PAY{}-Z%';".format(TAG))
        if CREATED:
            sql(
                "yichen_payment",
                "delete from t_payment where payment_no in ({});".format(
                    ", ".join("'{}'".format(p) for p in CREATED)
                ),
            )
        redis("DEL", "yichen:payment:zombie:cursor")
    except Exception as exc:  # noqa: BLE001
        print("清理失败（不影响结论）: {}".format(exc))
    try:
        restore_env_wait_pay()
    except Exception as exc:  # noqa: BLE001
        print("恢复环境数据失败: {}".format(exc))


def main():
    token = login()
    # 先把库存补齐：探针和堵路单共 11 单，前面步骤可能已经把 1001 的库存耗光
    reset_stock()
    probe, probes = wait_ready(token)
    if not probe:
        bad("A 下单链路就绪", "90 秒内 order→payment 没打通")
        return finish()
    # 探针单留着会被算进堵路：全部取消，再把还挂着 WAIT_PAY 的支付单删掉。
    # 只处理最后一条是不够的——重试期间每次 place 成功都会留一条。
    for order_no, _ in probes:
        http("POST", GATEWAY + "/api/orders/{}/cancel".format(order_no), token=token)
    time.sleep(3)
    left = sql(
        "yichen_payment",
        "select count(*) from t_payment where order_no in ({}) and status='WAIT_PAY';".format(
            ", ".join("'{}'".format(o) for o, _ in probes)
        ),
    )
    if left not in ("", "0"):
        sql(
            "yichen_payment",
            "delete from t_payment where order_no in ({}) and status='WAIT_PAY';".format(
                ", ".join("'{}'".format(o) for o, _ in probes)
            ),
        )
    ok("A 下单链路就绪", "{} 次探针，残留 WAIT_PAY 已清 {}".format(len(probes), left or 0))

    hidden = hide_env_wait_pay()
    if hidden:
        print("  环境里原有 {} 条 WAIT_PAY，已临时挪出时间窗（结束后还原）".format(hidden))

    redis("DEL", "yichen:payment:zombie:cursor")

    print("\n[B] 造 {} 条堵路单（订单还在等付款）+ {} 条真僵尸（订单不存在）".format(BLOCKER_COUNT, ZOMBIE_COUNT))
    blockers = []
    for i in range(BLOCKER_COUNT):
        order_no, payment_no = place(token, "blocker-{}".format(i))
        if not payment_no:
            bad("B 造数", "第 {} 单下单失败".format(i + 1))
            return finish()
        blockers.append((order_no, payment_no))
        CREATED.append(payment_no)

    # 排序键是 (create_time, id)，造数的先后顺序不再天然等于扫描顺序：
    # 显式把堵路单排到 90 秒前、真僵尸排到 60 秒前，顺序就固定了。
    # 都压在 2 分钟以内，避开主动查单任务（它只查 2~30 分钟前的单）。
    sql(
        "yichen_payment",
        "update t_payment set create_time = now() - interval 90 second where order_no in ({});".format(
            ", ".join("'{}'".format(o) for o, _ in blockers)
        ),
    )

    zombiess = seed_zombies()
    # 也记进 CREATED：TAG 前缀的删除是主路径，这里做双保险
    CREATED.extend(zombiess)

    states = [payment_status(p) for _, p in blockers]
    zstates = [payment_status(p) for p in zombiess]
    if all(s == "WAIT_PAY" for s in states) and all(s == "WAIT_PAY" for s in zstates):
        ok(
            "B 造场景",
            "堵路 {} 条（订单 PENDING_PAYMENT）排在真僵尸 {} 条之前".format(BLOCKER_COUNT, ZOMBIE_COUNT),
        )
    else:
        bad("B 造场景", "状态不符 blockers={} zombies={}".format(states, zstates))
        return finish()

    # 把窗口内的实际顺序打出来：CI 上红了，这段就是第一手证据
    print("    窗口内顺序（create_time, id）：")
    for row in sql(
        "yichen_payment",
        "select payment_no, create_time, id from t_payment where deleted = 0"
        " and status = 'WAIT_PAY' and create_time < now() + interval 1 minute"
        " order by create_time, id limit {};".format(BLOCKER_COUNT + ZOMBIE_COUNT),
    ).splitlines()[:BLOCKER_COUNT + ZOMBIE_COUNT]:
        print("      " + row)

    print("\n[C] 第 1 轮：容量 10，被堵路单吃满，一条僵尸都清不到")
    r1 = trigger_cleanup(-1)
    if r1 is None:
        bad("C 清理接口可用", "手动触发返回非 200")
        return finish()
    print("    扫描={} 关闭={} 跳过={}".format(r1.get("scanned"), r1.get("closed"), r1.get("skipped")))
    if r1.get("scanned") == BLOCKER_COUNT and r1.get("closed") == 0:
        ok("C 第 1 轮扫满配额但没清到东西", "扫描={} 关闭=0".format(r1.get("scanned")))
    else:
        bad("C 第 1 轮扫满配额但没清到东西", "结果={}".format(r1))

    print("\n[D] 第 2 轮：游标接着往下扫，3 条真僵尸必须被清掉")
    r2 = trigger_cleanup(-1)
    if r2 is None:
        bad("D 清理接口可用", "手动触发返回非 200")
        return finish()
    print("    扫描={} 关闭={} 跳过={}".format(r2.get("scanned"), r2.get("closed"), r2.get("skipped")))
    zafter = [payment_status(p) for p in zombiess]
    if r2.get("closed") == ZOMBIE_COUNT and all(s == "CLOSED" for s in zafter):
        ok("D 第 2 轮摸到了真僵尸", "关闭={} 三条全 CLOSED".format(r2.get("closed")))
    else:
        bad(
            "D 第 2 轮摸到了真僵尸",
            "第 2 轮 关闭={}，僵尸状态={}（游标没推进的话，这一轮扫的还是队头那批）".format(
                r2.get("closed"), zafter
            ),
        )

    bafter = [payment_status(p) for _, p in blockers]
    if all(s == "WAIT_PAY" for s in bafter):
        ok("E 堵路单没被误伤", "{} 条仍 WAIT_PAY".format(BLOCKER_COUNT))
    else:
        bad("E 堵路单没被误伤", "被动了：{}".format(bafter))

    cursor = redis("EXISTS", "yichen:payment:zombie:cursor")
    if cursor == "0":
        ok("F 扫到底后游标清空", "下一轮从头再来（在途单可能已经超时关单）")
    else:
        bad("F 扫到底后游标清空", "游标还在，EXISTS={}".format(cursor))

    return finish()


def finish():
    cleanup()
    passed = sum(1 for r in results if r[0])
    print("\n{}/{} 项通过".format(passed, len(results)))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n中断，清理造数…")
        cleanup()
        sys.exit(130)