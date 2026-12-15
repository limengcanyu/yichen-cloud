#!/usr/bin/env python3
"""payment 调 order 的调用纪律：读超时、时间预算、熔断、调度线程互不阻塞。

payment 一直到第五十二轮才第一次成为 Feign 调用方（清理僵尸单要问订单服务）。
之前它一个调用别人的地方都没有，所以 spring.cloud.openfeign 一段都没配——
不配的默认值是 connect 10s / read 60s。

三个后果，一个比一个严重：

1. 一次订单状态查询最坏等 60 秒；
2. max-duration-millis=20000 只在"批末"检查，一批 100 条，一条卡住就把整轮按在
   天花板上，预算形同虚设；
3. @EnableScheduling 默认只有 1 个调度线程，三个 @Scheduled（主动查单 / 退款重试 /
   僵尸清理）抢同一个。清理卡住，退款重试就跟着停——用户退不到钱。

怎么稳定复现"下游慢"：order 的内部状态接口带一个 yichen.order.internal.status-delay-millis
开关（每请求现读 Environment，默认 0）。脚本通过 Nacos 把它改成 5000，比 payment 的
read-timeout(2000) 大——如果超时生效，每次调用都失败；如果没生效，每次调用 5 秒后
"成功"，20 条全被清掉。两种结果不会混淆。

用法：
    python3 scripts/verify-payment-feign-timeout.py
"""

import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GATEWAY = "http://127.0.0.1:8088"
PAYMENT = "http://127.0.0.1:8205"
NACOS = "http://127.0.0.1:8848"
DATA_ID = "yichen-order-service.yaml"
GROUP = "YICHEN"
TENANT = "public"
DELAY_KEY = "yichen.order.internal.status-delay-millis"
DELAY_VALUE = 5000
COMPOSE = ("docker", "compose", "-f", "deploy/docker-compose.yml")
INTERNAL_KEY = "yichen-internal-dev-key"
PRODUCT_ID = 1001
START_STOCK = 60
ZOMBIE_COUNT = 20

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


def http(method, url, token=None, body=None, headers=None, timeout=120, raw=False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode() or ""
            return resp.status, (text if raw else json.loads(text or "{}"))
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read().decode()
            return exc.code, (text if raw else json.loads(text or "{}"))
        except Exception:  # noqa: BLE001
            return exc.code, {}
    except Exception:  # noqa: BLE001
        return 0, {}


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


def delete_nacos():
    q = urllib.parse.urlencode({"dataId": DATA_ID, "group": GROUP, "tenant": TENANT})
    req = urllib.request.Request(NACOS + "/nacos/v1/cs/configs?" + q, method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read().decode().strip()
    except urllib.error.HTTPError:
        return "already-gone"


def with_delay(base, millis):
    """在原有内容上覆盖这个键，其它键一个字不动"""
    lines = [ln for ln in (base or "").splitlines() if not ln.strip().startswith(DELAY_KEY)]
    lines.append("{}: {}".format(DELAY_KEY, millis))
    return "\n".join(lines) + "\n"


def login():
    for _ in range(15):
        st, body = http("POST", GATEWAY + "/api/auth/login", body={"username": "admin", "password": "admin123"})
        if st == 200:
            return body["data"]["accessToken"]
        time.sleep(1)
    return None


def place(token, tag):
    st, body = http(
        "POST",
        GATEWAY + "/api/orders",
        token=token,
        body={"items": [{"productId": PRODUCT_ID, "quantity": 1}]},
        headers={"X-Idempotency-Key": "feign-to-{}-{}".format(int(time.time()), tag)},
    )
    if st != 200:
        return None, None
    data = body.get("data", {})
    return data.get("orderNo"), data.get("paymentNo")


def payment_status(payment_no):
    rows = sql("yichen_payment", "select status from t_payment where payment_no='{}';".format(payment_no))
    return rows.split("\t")[0] if rows else None


def trigger(min_age=0, max_batches=1):
    started = time.time()
    st, body = http(
        "POST",
        PAYMENT + "/internal/payments/zombies/cleanup?minAgeMinutes={}&maxBatches={}".format(min_age, max_batches),
        headers={"X-Internal-Key": INTERNAL_KEY},
        timeout=180,
    )
    return st, body.get("data", {}), round(time.time() - started, 1)


def reset_stock():
    sql("yichen_inventory", "update t_inventory set available = {} where product_id = {};".format(START_STOCK, PRODUCT_ID))
    subprocess.run(
        [*COMPOSE, "exec", "-T", "redis", "redis-cli", "DEL", "yichen:inventory:{}".format(PRODUCT_ID)],
        capture_output=True,
        timeout=60,
    )


def main():
    token = login()
    if not token:
        bad("A 登录", "拿不到 token")
        return finish()
    no, _ = place(token, "probe")
    if not no:
        bad("A 下单链路就绪", "下单失败")
        return finish()
    http("POST", GATEWAY + "/api/orders/{}/cancel".format(no), token=token)
    ok("A 下单链路就绪")

    original = read_nacos()
    try:
        reset_stock()
        print("\n[B] 造 {} 条僵尸单（下单 → 取消 → 支付单改回 WAIT_PAY）".format(ZOMBIE_COUNT))
        zombies = []
        for i in range(ZOMBIE_COUNT):
            order_no, pay_no = place(token, "z{}".format(i))
            if not order_no:
                bad("B 造场景", "第 {} 单下单失败".format(i))
                return finish()
            http("POST", GATEWAY + "/api/orders/{}/cancel".format(order_no), token=token)
            sql("yichen_payment", "update t_payment set status='WAIT_PAY' where payment_no='{}';".format(pay_no))
            zombies.append(pay_no)
        states = {payment_status(p) for p in zombies}
        if states == {"WAIT_PAY"}:
            ok("B 造场景", "{} 条 WAIT_PAY".format(len(zombies)))
        else:
            bad("B 造场景", "状态不符 {}".format(states))
            return finish()

        print("\n[C] 让订单状态查询慢 5 秒（> payment 的 2 秒读超时），跑一轮清理")
        publish_nacos(with_delay(original, DELAY_VALUE))
        time.sleep(12)  # 等 Nacos 推送 + order 更新 Environment

        st, result, elapsed = trigger(0, 1)
        if st != 200:
            bad("C 清理接口没崩", "HTTP {}".format(st))
            return finish()
        ok("C 清理接口没崩", "HTTP 200")

        if result.get("closed", 0) == 0:
            ok("D 读超时生效：慢下游一条都关不掉", "closed=0 扫描={} 跳过={} 失败={}".format(
                result.get("scanned"), result.get("skipped"), result.get("failed")))
        else:
            bad("D 读超时生效：慢下游一条都关不掉",
                "closed={} —— 每条都在 5 秒后「成功」返回了，说明超时被放宽或去掉了".format(result.get("closed")))

        # 每条撞 2 秒超时，第 10 条之后熔断开闸不再等；整轮还被 20 秒预算兜着。
        # 没超时的话每条 5 秒，4 条就把 20 秒预算吃满——所以这个断言单独看不够，
        # "预算在条目级而不是批末"由单测 stopsAtTimeBudgetEvenInsideOneBatch 守。
        if elapsed < 35:
            ok("E 整轮被时间预算兜住", "{} 秒返回（每条最坏 2 秒，预算 20 秒）".format(elapsed))
        else:
            bad("E 整轮被时间预算兜住", "{} 秒 —— 远超 20 秒预算".format(elapsed))

        print("\n[F] 再跑两轮：熔断应该开闸，不再白等")
        _, r2, e2 = trigger(0, 1)
        _, r3, e3 = trigger(0, 1)
        if e3 < 8 and r3.get("closed", 0) == 0:
            ok("F 熔断开闸后立即放弃", "第二轮 {} 秒 / 第三轮 {} 秒，closed=0".format(e2, e3))
        else:
            bad("F 熔断开闸后立即放弃", "第二轮 {} 秒 / 第三轮 {} 秒 结果={}".format(e2, e3, r3))

        print("\n[G] 调度线程：三个定时任务必须各有一个线程")
        # actuator 也被 JWT 过滤器挡着，带 token 才读得到
        st, dump = http("GET", PAYMENT + "/actuator/threaddump", token=token, timeout=60)
        names = [t.get("threadName", "") for t in (dump.get("threads") or [])] if st == 200 else []
        # 前缀在第七十八轮从 Boot 默认的 scheduling- 改成了 sched-payment-：
        # 两种都认，否则改一次命名就把这条断言打红（CI run 49436577334 第 26 步）
        found = sorted(
            n for n in names if n.startswith("sched-payment-") or n.startswith("scheduling-")
        )
        if len(found) >= 3:
            ok("G 调度线程池分开了", "{}".format(", ".join(found)))
        else:
            bad("G 调度线程池分开了", "只看到 {} —— 池大小 1 时清理卡住会连带停掉退款重试".format(found))

        print("\n[H] 延迟撤掉，熔断半开后必须能恢复清理")
        publish_nacos(with_delay(original, 0))
        time.sleep(15)  # 10 秒开闸期 + 推送
        st, result, elapsed = trigger(0, 2)
        closed_states = [payment_status(p) for p in zombies]
        if closed_states.count("CLOSED") >= ZOMBIE_COUNT - 2:
            ok("H 恢复后能正常清理", "{} 条已 CLOSED（{} 秒，closed={}）".format(
                closed_states.count("CLOSED"), elapsed, result.get("closed")))
        else:
            bad("H 恢复后能正常清理", "只有 {} 条 CLOSED，结果={}".format(closed_states.count("CLOSED"), result))
    finally:
        # 恢复到脚本开始前的样子：原来没有这个 dataId 就删掉
        if original is None:
            delete_nacos()
        else:
            publish_nacos(with_delay(original, 0))
        reset_stock()
        print("库存已恢复为 {}，Nacos 配置已还原".format(START_STOCK))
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
