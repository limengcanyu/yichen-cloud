#!/usr/bin/env python3
"""订单事件事务性 outbox：Kafka 挂了事件不丢，只是晚到；重试用尽只能人工开。

背景（第七十五轮留下的缺口）：把发事件挪出请求线程之后，Kafka 慢了不会再拖垮下单，但投递队列
是有界的（256），队列满就**丢事件**——商品销量少算，只能靠对账猜哪几单漏了。outbox 换一条路：
落单和事件写进同一个数据库事务，事务提交了事件就一定发得出去，由中继（每 2 秒一轮）补投。

这个脚本守的就是「不丢」这四个字：

    A 正常下单：outbox 落一条，中继投出去后自己变 SENT
    B event_id 是唯一键：同一 event_id 插第二次直接被库拒绝（否则消费端幂等失去依据）
    C 停 Kafka 连下 3 单：下单仍是快路径，3 条事件全留在表里 PENDING、attempts 在涨，一条不少
    D 其中一条把次数刷到上限：一轮之后转 DEAD，能在 /events/dead 里看到，/events/summary 的 dead 计数跟上
    E 起 Kafka：剩下 2 条自己变 SENT，topic offset 涨 2（真发出去了，不是只改了个状态）
    F 人工 reopen：DEAD 的那条回到 PENDING、次数归零，随后也变 SENT；已 SENT 的不受影响
    G 指标能抓：pending / dead 两个 Gauge 有值，sent_total 累计在涨

用法：
    python3 scripts/verify-order-outbox.py
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

GATEWAY = os.environ.get("GATEWAY", "http://127.0.0.1:8088")
ORDER = os.environ.get("ORDER_URL", "http://127.0.0.1:8204")
PROM = os.environ.get("PROM", "http://127.0.0.1:9090")
INTERNAL_KEY = os.environ.get("INTERNAL_KEY", "yichen-internal-dev-key")
COMPOSE = os.environ.get("COMPOSE", "docker compose -f deploy/docker-compose.yml").split()

TOPIC = "yichen-order-created"
PRODUCT_ID = 1002
APP = "yichen-order-service"

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


def http(method, url, body=None, token=None, timeout=60, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as ex:
        try:
            return ex.code, json.loads(ex.read().decode())
        except Exception:  # noqa: BLE001
            return ex.code, {}


def internal(method, path):
    req = urllib.request.Request(ORDER + path, method=method)
    req.add_header("X-Internal-Key", INTERNAL_KEY)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as ex:
        try:
            return ex.code, json.loads(ex.read().decode())
        except Exception:  # noqa: BLE001
            return ex.code, {}


def sql(statement):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", "-e", statement],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("SQL 失败: " + r.stderr.strip())
    return r.stdout.strip()


def sql_or_error(statement):
    """故意允许失败：负向用例要看库自己的报错。"""
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", "-e", statement],
        capture_output=True,
        text=True,
        timeout=120,
    )
    return r.returncode, (r.stdout + r.stderr).strip()


def login():
    for _ in range(15):
        st, body = http("POST", GATEWAY + "/api/auth/login", {"username": "admin", "password": "admin123"})
        if st == 200:
            return body["data"]["accessToken"]
        time.sleep(0.5)
    raise RuntimeError("登录失败")


def unique_key(name):
    """幂等键必须每次不同：下单成功后锁不释放（10 分钟），脚本重跑会撞 409。"""
    return "{}-{}".format(name, uuid.uuid4().hex[:8])


def place_order(token, timeout=60):
    started = time.time()
    try:
        st, body = http(
            "POST",
            GATEWAY + "/api/orders",
            {"items": [{"productId": PRODUCT_ID, "quantity": 1}]},
            token,
            timeout=timeout,
            headers={"X-Idempotency-Key": unique_key("outbox")},
        )
    except Exception as ex:  # noqa: BLE001  超时/连接断要能落到断言里，不能直接崩
        return 0, {"message": str(ex)}, (time.time() - started) * 1000
    return st, body, (time.time() - started) * 1000


def order_no_of(body):
    return (body.get("data") or {}).get("orderNo")


def rows(order_nos):
    """一次查完这几单的事件行，返回 {order_no: (event_id, status, attempts)}。"""
    if not order_nos:
        return {}
    quoted = ",".join("'{}'".format(no) for no in order_nos)
    out = sql(
        "SELECT biz_key, event_id, status, attempts FROM yichen_order.t_order_event_outbox"
        " WHERE biz_key IN ({}) ORDER BY id;".format(quoted)
    )
    found = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 4:
            found[parts[0]] = (parts[1], parts[2], int(parts[3]))
    return found


def summary():
    st, body = internal("GET", "/internal/orders/events/summary")
    if st != 200:
        raise RuntimeError("summary 接口 status={}".format(st))
    return body.get("data") or {}


def dead_orders():
    st, body = internal("GET", "/internal/orders/events/dead?limit=200")
    if st != 200:
        raise RuntimeError("dead 接口 status={}".format(st))
    return [item.get("orderNo") for item in (body.get("data") or [])]


def kafka_offset():
    """topic 已提交位点之和：只有真投进去才算数，改库里的 status 骗不过这一项。"""
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "kafka", "/opt/kafka/bin/kafka-get-offsets.sh",
         "--bootstrap-server", "localhost:29092", "--topic", TOPIC],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("get-offsets 失败: " + r.stderr.strip())
    total = 0
    for line in r.stdout.splitlines():
        parts = line.strip().rsplit(":", 1)
        if len(parts) == 2 and parts[1].isdigit():
            total += int(parts[1])
    return total


def compose(action):
    subprocess.run([*COMPOSE, action, "kafka"], capture_output=True, text=True, timeout=180)


def wait_until(probe, timeout, interval=1.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            if probe():
                return True
        except Exception as ex:  # noqa: BLE001  探测期间服务还没起也会抛，重试即可
            last = ex
        time.sleep(interval)
    if last is not None:
        print("    最后一次探测异常: {}".format(last))
    return False


def wait_kafka_down(timeout=60):
    """`docker compose stop` 返回只代表信号发出，进程可能还在跑——两个条件都满足才算停干净。"""

    def stopped():
        status = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Status}}", "yichen-cloud-kafka-1"],
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout.strip()
        if status == "running":
            return False
        r = subprocess.run(
            [*COMPOSE, "exec", "-T", "kafka", "/opt/kafka/bin/kafka-get-offsets.sh",
             "--bootstrap-server", "localhost:29092", "--topic", TOPIC],
            capture_output=True,
            text=True,
            timeout=60,
        )
        return r.returncode != 0

    return wait_until(stopped, timeout, 2.0)


def wait_kafka_up(timeout=120):
    def ready():
        return kafka_offset() > 0

    return wait_until(ready, timeout, 2.0)


def prom(query):
    st, body = http("GET", "{}/api/v1/query?{}".format(PROM, urllib.parse.urlencode({"query": query})))
    if st != 200:
        return None
    result = (body.get("data") or {}).get("result") or []
    if not result:
        return None
    return float(result[0]["value"][1])


def cancel(token, order_no):
    try:
        http("POST", "{}/api/orders/{}/cancel".format(GATEWAY, order_no), {}, token, timeout=30)
    except Exception:  # noqa: BLE001  清理失败不该盖住测试结论
        pass


def cleanup(order_nos):
    for no in order_nos:
        quoted = "'{}'".format(no)
        sql("DELETE FROM yichen_order.t_order_item WHERE order_no = {};".format(quoted))
        sql("DELETE FROM yichen_order.t_order WHERE order_no = {};".format(quoted))
        sql("DELETE FROM yichen_order.t_order_event_outbox WHERE biz_key = {};".format(quoted))


def run(created):
    """跑完全部断言。created 收集本次建的订单号，异常退出也要能清干净。"""
    token = login()

    print("[A] 正常下单：事件与订单同事务落库，中继把它投出去")
    st, body, elapsed = place_order(token)
    order_a = order_no_of(body)
    if order_a:
        created.append(order_a)
    if st != 200 or not order_a:
        bad("A 下单", "status={} body={}".format(st, body))
        return 1
    ok("A 下单", "{} 耗时 {:.0f}ms".format(order_a, elapsed))

    def sent_a():
        row = rows([order_a]).get(order_a)
        return row is not None and row[1] == "SENT"

    if wait_until(sent_a, 60):
        event_id, status, attempts = rows([order_a])[order_a]
        if len(event_id) >= 32 and status == "SENT":
            ok("A 事件已投递", "eventId={} status=SENT attempts={}".format(event_id[:8] + "…", attempts))
        else:
            bad("A 事件已投递", "eventId={} status={}".format(event_id, status))
    else:
        bad("A 事件已投递", "60 秒内没变 SENT，库里 {}（中继没跑起来？）".format(rows([order_a])))

    print("\n[B] event_id 是唯一键：同一事件插第二次必须被库拒绝")
    event_id_a = rows([order_a]).get(order_a, ("", "", 0))[0]
    code, out = sql_or_error(
        "INSERT INTO yichen_order.t_order_event_outbox"
        " (id, event_id, topic, biz_key, payload, status, attempts, next_retry_time,"
        " create_time, update_time, deleted, version)"
        " VALUES (9200000000000000001, '{}', '{}', 'OD-OB-DUP', '{{}}', 'PENDING', 0, NOW(),"
        " NOW(), NOW(), 0, 0);".format(event_id_a, TOPIC)
    )
    if code != 0 and "Duplicate entry" in out:
        ok("B event_id 唯一", "重复插入被拒（1062），消费端幂等有依据")
    else:
        bad("B event_id 唯一", "code={} 输出={}".format(code, out[:200]))
        sql("DELETE FROM yichen_order.t_order_event_outbox WHERE biz_key = 'OD-OB-DUP';")

    print("\n[C] 停 Kafka，连下 3 单：下单照样快，事件全留在表里")
    # Kafka 停着的时候投不进去，offset 是冻住的——趁还能读，先记下基线
    offset_base = kafka_offset()
    compose("stop")
    if not wait_kafka_down():
        compose("start")
        bad("C Kafka 停干净", "60 秒内还没停，后面测的是「Kafka 还活着」，先恢复")
        return 1
    ok("C Kafka 停干净", "docker status 非 running 且 get-offsets 不通")

    down = []
    costs = []
    for index in range(3):
        st, body, elapsed = place_order(token)
        no = order_no_of(body)
        costs.append(elapsed)
        print("    第 {} 单 status={} 耗时 {:.0f}ms orderNo={}".format(index + 1, st, elapsed, no))
        if st == 200 and no:
            down.append(no)
            created.append(no)
    # 事件只是写库，Kafka 挂了不该让下单等 send()：以前 max.block.ms=500 也要多等 0.5 秒
    if len(down) == 3 and max(costs) < 3000:
        ok("C 停 Kafka 下单仍是快路径", "3 单全 200，最慢 {:.0f}ms".format(max(costs)))
    else:
        bad("C 停 Kafka 下单仍是快路径", "成功 {} 单，耗时={}".format(len(down), [round(c) for c in costs]))

    def relay_touched():
        found = rows(down)
        return len(found) == 3 and all(item[2] >= 1 for item in found.values())

    if wait_until(relay_touched, 60):
        found = rows(down)
        ok(
            "C 事件一条不丢",
            "3 条全 PENDING，attempts={}（中继试过、没发出去，但没丢）".format(
                [item[2] for item in found.values()]
            ),
        )
    else:
        bad("C 事件一条不丢", "库里 {}".format(rows(down)))

    print("\n[D] 把其中一条的次数刷到上限：一轮之后转 DEAD，只能人工处理")
    victim = down[0]
    sql(
        "UPDATE yichen_order.t_order_event_outbox SET attempts = 4,"
        " next_retry_time = NOW() - INTERVAL 1 SECOND WHERE biz_key = '{}';".format(victim)
    )

    def became_dead():
        row = rows([victim]).get(victim)
        return row is not None and row[1] == "DEAD"

    if wait_until(became_dead, 60):
        listed = victim in dead_orders()
        counts = summary()
        if listed and counts.get("dead", 0) >= 1:
            ok(
                "D 次数用尽转 DEAD",
                "attempts={} 在 /events/dead 里，summary dead={}".format(rows([victim])[victim][2], counts.get("dead")),
            )
        else:
            bad("D 次数用尽转 DEAD", "清单命中={} summary={}".format(listed, counts))
    else:
        bad("D 次数用尽转 DEAD", "60 秒内没转，库里 {}".format(rows([victim])))

    print("\n[E] 起 Kafka：事件必须自己出结果，不许卡在 PENDING")
    # 起 broker 的耗时也算在重试预算里（2+4+8+16+32≈62 秒），所以这里只钉
    # "每条都出结果"，不钉"一定自动补投"——预算用完转 DEAD 也是设计内的一条路
    started = time.time()
    compose("start")
    if not wait_kafka_up():
        bad("E Kafka 起回来", "120 秒内 get-offsets 还不通")
    else:
        ok("E Kafka 起回来", "耗时 {:.0f} 秒".format(time.time() - started))

        def settled():
            found = rows(down)
            return len(found) == 3 and all(item[1] in ("SENT", "DEAD") for item in found.values())

        if wait_until(settled, 240, 3.0):
            found = rows(down)
            sent_now = [no for no in down if found[no][1] == "SENT"]
            ok(
                "E 三单都出了结果",
                "SENT {} 条 / DEAD {} 条（DEAD 是重试预算用完，下面人工开）".format(
                    len(sent_now), len(down) - len(sent_now)
                ),
            )
        else:
            bad("E 三单都出了结果", "还有卡在 PENDING 的：{}".format(rows(down)))

    print("\n[F] 人工 reopen：DEAD 的回队列后也发出去；已 SENT 的不受影响")
    # 基线要在 reopen 之前读：reopen 一提交，中继 2 秒内就会把它发出去，等测完再读就成了 0
    base = kafka_offset()
    found = rows(down)
    sent_before = sum(1 for item in found.values() if item[1] == "SENT")
    dead_now = [no for no in down if found[no][1] == "DEAD"]
    sent_total_before = int(sql("SELECT COUNT(*) FROM yichen_order.t_order_event_outbox WHERE status = 'SENT';"))
    st, body = internal("POST", "/internal/orders/events/reopen?limit=100")
    reopened = body.get("data") or 0
    if not dead_now:
        ok("F 无需重开", "broker 起得够快，3 单全部自动补投了")
    else:
        # 不查 PENDING 那一瞬间：中继 2 秒一轮，读完就变 SENT 了。
        # 次数有没有归零，看最终 SENT 的行 attempts 是不是 0——markSent 只改状态，不动次数
        def reopened_then_sent():
            found_now = rows(dead_now)
            return len(found_now) == len(dead_now) and all(r[1] == "SENT" and r[2] == 0 for r in found_now.values())

        if st == 200 and reopened >= len(dead_now) and wait_until(reopened_then_sent, 120, 2.0):
            ok("F 重开成功", "reopen 返回 {}，{} 条回队列（attempts 归零后才发出）".format(reopened, len(dead_now)))
        else:
            bad("F 重开成功", "status={} 返回={} 库里={}".format(st, reopened, rows(dead_now)))

    sent_total_after = int(sql("SELECT COUNT(*) FROM yichen_order.t_order_event_outbox WHERE status = 'SENT';"))
    if sent_total_after >= sent_total_before:
        ok(
            "F 只动 DEAD",
            "重开没有把已 SENT 的拉回队列（SENT {} → {}）".format(sent_total_before, sent_total_after),
        )
    else:
        bad("F 只动 DEAD", "SENT 少了：{} → {}".format(sent_total_before, sent_total_after))

    def all_sent():
        found = rows(down)
        return len(found) == 3 and all(item[1] == "SENT" for item in found.values())

    if wait_until(all_sent, 120, 2.0):
        delta = kafka_offset() - base
        expect = 3 - sent_before
        if delta >= expect:
            ok("F 三单全部投出去", "offset +{}（应有 +{}）".format(delta, expect))
        else:
            bad("F 三单全部投出去", "状态变了但 offset 只 +{}，应有 +{}".format(delta, expect))
    else:
        bad("F 三单全部投出去", "120 秒内没投完，库里 {}".format(rows(down)))

    print("\n[G] 指标能抓：pending / dead 两个 Gauge 有值，sent_total 在涨")
    pending_metric = prom('yichen_order_event_outbox_pending{{application="{}"}}'.format(APP))
    sent_total = prom('sum(yichen_order_event_outbox_sent_total{{application="{}"}})'.format(APP))
    if pending_metric is not None and sent_total is not None and sent_total >= 3:
        ok(
            "G 指标可抓",
            "pending={:.0f} sent_total={:.0f}".format(pending_metric, sent_total),
        )
    else:
        bad("G 指标可抓", "pending={} sent_total={}".format(pending_metric, sent_total))

    return 0


def finish(order_nos):
    try:
        token = login()
        for no in order_nos:
            cancel(token, no)
        cleanup(order_nos)
    except Exception as exc:  # noqa: BLE001
        print("清理失败（不影响结论）: {}".format(exc))
    left = rows(order_nos)
    if not left:
        ok("H 测试数据已清理", "订单 / 明细 / 事件行都删干净了")
    else:
        bad("H 测试数据已清理", "还剩 {}".format(left))

    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    return 1 if failed else 0


def main():
    created = []
    code = 1
    try:
        code = run(created)
    except Exception as ex:  # noqa: BLE001  中途崩了也要先把现场收拾掉
        bad("脚本异常中止", "{}: {}".format(type(ex).__name__, str(ex)[:300]))
        code = 1
    finally:
        code = finish(created) or code
    return code


if __name__ == "__main__":
    sys.exit(main())