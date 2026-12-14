#!/usr/bin/env python3
"""故障注入：把 Kafka 停掉，验证消息中间件不可用不会拖垮下单主流程。

要验证的四件事：

1. 停服期间下单仍然是 200——事件只是写进行本地消息表（outbox），不能反过来让用户下不了单；
2. 库存扣减照旧准确——Kafka 挂掉不能影响数据库侧的一致性；
3. 日志里真的出现"事件发送失败"——否则说明 Kafka 根本没停成，这个用例在空转；
4. 恢复后 offset 必须增长——只断言"不报错"不够，要证明事件真的写进去了；
   停服期间那几单的事件最终必须全部 SENT：自己补投，或者超过重试预算转 DEAD 后
   经 /events/reopen 补投（62 秒预算是有边界的，broker 重启经常超过它）。

另外看一个容易忽略的点：Kafka 停掉后 producer 的元数据还在缓存里，
send() 直接进累加器就返回，所以耗时不该劣化。如果这里变慢，
说明连的是真死掉的 broker 且元数据已过期，max.block.ms 在起作用。

用法：
    python3 scripts/verify-mq-down.py
    python3 scripts/verify-mq-down.py --rounds 8 --compose deploy/docker-compose.yml

无论成功失败，脚本结束前都会尝试把 Kafka 重新拉起来。
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

GATEWAY = "http://127.0.0.1:8088"
ORDER = "http://127.0.0.1:8204"
INTERNAL_KEY = "yichen-internal-dev-key"
KAFKA_CONTAINER = "yichen-cloud-kafka-1"
ORDER_CONTAINER = "yichen-cloud-order-service-1"
TOPIC = "yichen-order-created"
MYSQL = ("docker", "compose", "-f", "deploy/docker-compose.yml", "exec", "-T", "mysql",
         "mysql", "-uroot", "-pyichen123456", "-N", "-B", "-e")


def http(method, url, token=None, body=None, headers=None, timeout=30):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}
    except Exception as e:  # noqa: BLE001
        return 0, {"raw": repr(e)}


def compose(compose_file, *args):
    env = dict(os.environ, MYSQL_PORT=os.environ.get("MYSQL_PORT", "3307"))
    return subprocess.run(["docker", "compose", "-f", compose_file] + list(args),
                          capture_output=True, text=True, env=env)


def stock():
    out = subprocess.run(list(MYSQL) + ["select available from yichen_inventory.t_inventory "
                                        "where product_id=1001"], capture_output=True, text=True)
    return int(out.stdout.strip())


def inventory_logs(order_nos):
    """按订单号取库存流水：{order_no: [(type, quantity), ...]}。

    比"总库存减了几件"更硬：总库存会被别的任务在同一时间窗里抬高（超时关单回补、
    毒单回补），而这些流水只会由这几单自己写出来。
    """
    if not order_nos:
        return {}
    quoted = ",".join("'%s'" % no for no in order_nos)
    out = subprocess.run(list(MYSQL) + [
        "select order_no, type, quantity from yichen_inventory.t_inventory_log "
        "where order_no in (%s) order by id" % quoted], capture_output=True, text=True)
    logs = {}
    for line in out.stdout.strip().splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            logs.setdefault(parts[0], []).append((parts[1], int(parts[2])))
    return logs


def topic_offset():
    """返回 topic 所有分区 offset 之和；拿不到就返回 None。"""
    out = subprocess.run(["docker", "exec", KAFKA_CONTAINER, "/opt/kafka/bin/kafka-get-offsets.sh",
                          "--bootstrap-server", "localhost:9092", "--topic", TOPIC],
                         capture_output=True, text=True)
    if out.returncode != 0:
        return None
    # broker 刚起时命令会退成功但 stdout 只有 WARN，解析不到分区要返回 None，
    # 不能返回 0——0 会被当成一个正常的基线，后面"offset 有增长"就永远成立。
    parsed = 0
    for line in out.stdout.strip().splitlines():
        parts = line.rsplit(":", 1)
        if len(parts) == 2 and parts[1].isdigit():
            parsed += 1
    if parsed == 0:
        return None
    total = 0
    for line in out.stdout.strip().splitlines():
        parts = line.rsplit(":", 1)
        if len(parts) == 2 and parts[1].isdigit():
            total += int(parts[1])
    return total


def wait_offset(timeout=120):
    """等到能读到 topic offset 视为 Kafka 就绪。

    compose 里 kafka 没有 healthcheck（只有 service_started），用 docker inspect
    查健康状态永远是空的；而 broker 刚起时的头几秒连 AdminClient 都连不上，
    所以直接以"能不能读到 offset"作为就绪信号。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = topic_offset()
        if value is not None:
            return value
        time.sleep(3)
    return None


def wait_offset_at_least(target, timeout=60, interval=2.0):
    """等到 offset 至少到 target。

    第七十六轮之后事件走的是 outbox + 中继（2 秒一轮），下单接口 200 只代表
    "事件进了本地表"，offset 要等中继真投出去才动。原来这里是单点采样，CI 上
    就这么红过：恢复后下单 200，紧接着读 offset，355 -> 355。
    """
    deadline = time.time() + timeout
    value = topic_offset()
    while time.time() < deadline and (value is None or value < target):
        time.sleep(interval)
        value = topic_offset()
    return value


def outbox_statuses(order_nos):
    """这几单在 outbox 里的状态分布，返回 {status: count}。"""
    if not order_nos:
        return {}
    quoted = ",".join("'%s'" % no for no in order_nos)
    out = subprocess.run(
        [*MYSQL, "SELECT status, COUNT(*) FROM yichen_order.t_order_event_outbox"
                 " WHERE biz_key IN (%s) GROUP BY status;" % quoted],
        capture_output=True, text=True)
    counts = {}
    for line in out.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 2:
            counts[parts[0]] = int(parts[1])
    return counts


def wait_outbox_sent(order_nos, timeout=90, interval=2.0):
    """等这几单的事件全部 SENT；超时返回最后一次的状态分布。"""
    deadline = time.time() + timeout
    counts = outbox_statuses(order_nos)
    while time.time() < deadline and counts.get("SENT") != len(order_nos):
        time.sleep(interval)
        counts = outbox_statuses(order_nos)
    return counts


def reopen_dead():
    status, body = http("POST", ORDER + "/internal/orders/events/reopen?limit=100",
                        headers={"X-Internal-Key": INTERNAL_KEY})
    if status != 200:
        return None
    return (body or {}).get("data") or 0


def place_order(token, tag, base=GATEWAY):
    return http("POST", base + "/api/orders", token=token,
                body={"items": [{"productId": 1001, "quantity": 1}]},
                headers={"X-Idempotency-Key": "mq-%s-%s" % (tag, uuid.uuid4().hex[:10])})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=GATEWAY)
    parser.add_argument("--rounds", type=int, default=5, help="停服期间下多少单")
    parser.add_argument("--compose", default="deploy/docker-compose.yml")
    args = parser.parse_args()

    base = args.base

    status, body = http("POST", base + "/api/auth/login",
                        body={"username": "admin", "password": "admin123"})
    if status != 200 or not (body or {}).get("data"):
        print("登录失败: %s %s" % (status, body))
        return 2
    token = body["data"]["accessToken"]

    failures = []
    try:
        baseline_offset = wait_offset()
        if baseline_offset is None:
            print("[FAIL] 读不到 topic offset，Kafka 可能本来就没起来，先排查环境")
            return 1
        print("基线：topic %s offset %d" % (TOPIC, baseline_offset))

        print("\n停掉 Kafka…")
        compose(args.compose, "stop", "kafka")
        stopped_at = time.time()
        time.sleep(3)

        # 先下一单预热（不计入）：第一单要建连接、Nacos/Feign 缓存都还冷，
        # 在 CI 上这一单能到 3 秒，跟"Kafka 挂了"没关系。拿它做判定等于测环境。
        warm_status, _ = place_order(token, "warmup", base)
        print("预热单 http=%s（不计入耗时统计）" % warm_status)

        # 库存基线要在预热单之后读：预热单也成功扣了库存，算进基线里才对得上
        before_stock = stock()

        results = []
        order_nos = []
        for i in range(args.rounds):
            started = time.time()
            status, body = place_order(token, "down%d" % i, base)
            order_no = ((body or {}).get("data") or {}).get("orderNo")
            if order_no:
                order_nos.append(order_no)
            results.append({
                "http": status,
                "code": (body or {}).get("code"),
                "cost": time.time() - started,
            })

        codes = sorted({(r["http"], r["code"]) for r in results})
        print("停服期间 %d 次下单，响应分布 %s" % (len(results), codes))
        costs = sorted(r["cost"] for r in results)
        p50 = costs[len(costs) // 2] * 1000
        print("耗时 p50 %.0fms  max %.0fms" % (p50, costs[-1] * 1000))

        not_200 = [r for r in results if r["http"] != 200]
        if not_200:
            failures.append("%d 次下单失败，Kafka 挂掉不该影响下单: %s"
                            % (len(not_200), sorted({(r["http"], r["code"]) for r in not_200})))

        # 元数据还在 producer 缓存里，send() 不该真的等——send() 本身是异步的
        # （DomainEventPublisher 只挂 whenComplete），所以正常 p50 应该在几十毫秒级。
        # 判定用"p50 + 超时单数"而不是单笔 max：CI 上偶发一单被 GC/CPU 抢到 2 秒，
        # 那不是"Kafka 拖慢主流程"（该脚本就因为这条单笔断言红过一次）。
        # 真踩到 max.block.ms(500ms) 时，是每单都在 0.5 秒以上，p50 一定看得出来。
        costs_ms = [r["cost"] * 1000 for r in results]
        costs_ms.sort()
        p50_ms = costs_ms[len(costs_ms) // 2]
        slow = [r for r in results if r["cost"] > 1.5]
        print("单笔耗时（预热单除外）: %s" % ", ".join("%.0fms" % c for c in costs_ms))
        if p50_ms > 1000:
            failures.append("停服期间下单 p50 %.0fms > 1000ms，发消息在阻塞主流程" % p50_ms)
        elif len(slow) >= 2:
            failures.append("%d/%d 单超过 1.5 秒（p50 %.0fms），不是偶发抖动"
                            % (len(slow), len(results), p50_ms))

        # 库存按单扣减：看这几单自己的流水，不看总库存的增减。
        # 总库存会被同一时间窗里别的补偿抬高（超时关单回补、毒单回补），
        # CI 上就因为这条红过一次：104 - 5 应为 99，实际 109（+5 是别人补回来的）。
        after_stock = stock()
        logs = inventory_logs(order_nos)
        wrong = {no: rows for no, rows in logs.items() if rows != [("DEDUCT", 1)]}
        missing = [no for no in order_nos if no not in logs]
        if missing or wrong:
            failures.append("库存没按单扣减：缺流水 %d 单，流水不对 %s" % (len(missing), list(wrong.items())[:3]))
        else:
            print("每单各有 1 条扣减流水（%d 单），总库存 %d -> %d（%+d，差额里可能含其它任务的补偿）"
                  % (len(order_nos), before_stock, after_stock, after_stock - before_stock))

        # 反向证据：确认 Kafka 真的断了、发送真的失败了。没有这条，用例可能空转。
        #
        # 这里必须轮询，不能查一次就下结论：send() 是异步的，失败回调要等
        # delivery.timeout.ms（5 秒）之后才会打日志。机器快的时候 5 单 3 秒就跑完了，
        # 立刻查日志一条都没有，会误判成"异常被吞"。CI 上因为这个红过一次。
        #
        # 第七十五轮把发送挪进了 OrderEventDispatcher：send() 阻塞抛出的异常现在由投递线程
        # 接住，日志文案是「下单事件投递失败」；whenComplete 回调那条仍是「事件发送失败」。
        # 两个都是"发不出去"的证据，认哪个都行——钉死其中一个等于把日志文案当契约。
        since = int(time.time() - stopped_at)
        deadline = time.time() + 20
        failed = 0
        while True:
            logs = subprocess.run(["docker", "logs", "--since", "%ds" % since, ORDER_CONTAINER],
                                  capture_output=True, text=True)
            text = logs.stdout + logs.stderr
            failed = text.count("事件发送失败") + text.count("下单事件投递失败")
            if failed > 0 or time.time() >= deadline:
                break
            time.sleep(1)
        if failed == 0:
            failures.append("日志里没有「事件发送失败 / 下单事件投递失败」，可能 Kafka 没停成，或者异常被吞了")
        else:
            print("日志出现发送失败记录 %d 次（确认发送确实失败过）" % failed)

        print("\n恢复 Kafka…")
        compose(args.compose, "start", "kafka")
    finally:
        compose(args.compose, "start", "kafka")

    if wait_offset() is None:
        failures.append("Kafka 120 秒内没能重新连上")
        print()
        for f in failures:
            print("[FAIL] " + f)
            print("::error::" + f)
        return 1

    time.sleep(15)  # 给 producer 重新拉元数据
    status, body = place_order(token, "up", base)
    if status != 200:
        failures.append("Kafka 恢复后下单失败: %s %s" % (status, body))
    else:
        print("恢复后下单 200")

    expected = baseline_offset + (1 if status == 200 else 0)
    after_offset = wait_offset_at_least(expected, 45)
    if after_offset is None:
        failures.append("恢复后读不到 topic offset")
    elif after_offset < expected:
        # 中继的重试预算是 2/4/8/16/32 秒共 5 次、约 62 秒。这段停服 + 恢复的耗时
        # 经常超过它，事件会转 DEAD —— 这是设计内的边界，不是"事件丢了"：
        # DEAD 的出口是人工重开（/events/reopen），重开之后必须补投成功。
        reopened = reopen_dead()
        if reopened is None:
            failures.append("恢复后 offset 没增长：%d -> %s，且 reopen 接口不通"
                            % (baseline_offset, after_offset))
        else:
            after_offset = wait_offset_at_least(expected, 90)
            if after_offset is None or after_offset < expected:
                failures.append("恢复后 offset 没增长：%d -> %s（reopen %d 条后仍然没投出去）"
                                % (baseline_offset, after_offset, reopened))
            else:
                print("自动补投窗口（约 62 秒）已错过，reopen %d 条后补投成功：offset %d -> %d"
                      % (reopened, baseline_offset, after_offset))
    else:
        print("恢复后事件已写入：offset %d -> %d" % (baseline_offset, after_offset))

    # 光看 offset 涨了不够：offset 只证明"至少有一条发出去了"。停服期间这几单的
    # 事件最后必须都是 SENT —— 自己补投或重开补投都算，一条都不能留在 PENDING/DEAD。
    counts = wait_outbox_sent(order_nos, 90)
    if counts.get("SENT") == len(order_nos):
        print("停服期间 %d 单的事件全部投递成功（%s）" % (len(order_nos), counts))
    else:
        failures.append("停服期间 %d 单的事件没有全部投递成功：%s" % (len(order_nos), counts))

    print()
    if failures:
        for f in failures:
            print("[FAIL] " + f)
            # CI 的日志匿名拉不到，annotation 是唯一能读到的失败细节
            print("::error::" + f)
        return 1
    print("[PASS] Kafka 不可用 → 下单仍 200、库存准确、事件留在 outbox → 恢复后中继补投")
    return 0


if __name__ == "__main__":
    sys.exit(main())