#!/usr/bin/env python3
"""商品销量累加验证：ORDER_CREATED 事件必须真的把件数加到商品上，且重复投递不能加两次。

这条链路此前是空转的——topic 有生产者、没有任何消费者，事件发出去就烂在 Kafka 里。
后来接了商品销量统计作为消费者，于是多了两个必须守住的行为：

1. **按件数累加**：买 2 件就加 2，不是加 1，也不能因为一次下单买了两个商品就漏掉其中一个；
2. **重复投递不重复累加**：Kafka 至少一次投递、消费端 rebalance 都可能让同一条消息被处理两次，
   销量一旦多加没有回滚路径。

第 2 条在这里用「把同一条消息原样再发一遍」来验证：读回刚下那单的事件，重新写进 topic，
销量必须一动不动。

另外要说明的是：销量是派生数据，不是账。Kafka 挂掉期间下单会照常成功（可用性优先），
那段时间的事件永久丢失，销量少算。所以这里只断言增量，不断言与订单总额对得上。

用法：
    python3 scripts/verify-sales.py
"""

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

GATEWAY = "http://127.0.0.1:8088"
COMPOSE = ("docker", "compose", "-f", "deploy/docker-compose.yml")
TOPIC = "yichen-order-created"
KAFKA_BIN = "/opt/kafka/bin"


def compose_exec(service, *args, stdin=None):
    return subprocess.run(
        [*COMPOSE, "exec", "-T", service, *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=120,
    )


def mysql(sql):
    r = compose_exec("mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", "-e", sql)
    if r.returncode != 0:
        raise RuntimeError("查库失败: " + r.stderr.strip())
    return r.stdout.strip()


def http(method, path, body=None, token=None, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(GATEWAY + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


def login():
    return http("POST", "/api/auth/login", {"username": "admin", "password": "admin123"})["data"][
        "accessToken"
    ]


def place_order(token, items):
    return http(
        "POST",
        "/api/orders",
        {"items": items},
        token,
        {"X-Idempotency-Key": "sales-" + uuid.uuid4().hex[:12]},
    )["data"]


def sales_of(product_ids):
    ids = ",".join(str(i) for i in product_ids)
    rows = mysql(f"select id, sales_count from yichen_product.t_product where id in ({ids})")
    return {int(line.split("\t")[0]): int(line.split("\t")[1]) for line in rows.splitlines() if line}


def wait_until(predicate, timeout=25, interval=0.5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def latest_offset():
    # 注意不要用 kafka-run-class.sh kafka.tools.GetOffsetShell：这个镜像里调用它返回空，
    # 退出码却是 0，读出来会被当成"topic 为空"而悄悄跳过验证。kafka-get-offsets.sh 是现成的。
    r = compose_exec(
        "kafka",
        "sh",
        "-c",
        f"{KAFKA_BIN}/kafka-get-offsets.sh --bootstrap-server localhost:9092 "
        f"--topic {TOPIC} --time -1",
    )
    # 输出形如 yichen-order-created:0:41，取最后一段即该分区下一条待写 offset
    total = 0
    for line in r.stdout.strip().splitlines():
        parts = line.strip().split(":")
        if len(parts) == 3:
            total += int(parts[2])
    return total


def read_last_event():
    end = latest_offset()
    if end == 0:
        return None
    r = compose_exec(
        "kafka",
        "sh",
        "-c",
        f"{KAFKA_BIN}/kafka-console-consumer.sh --bootstrap-server localhost:9092 "
        f"--topic {TOPIC} --partition 0 --offset {end - 1} --max-messages 1",
    )
    body = r.stdout.strip()
    return json.loads(body) if body else None


def republish(event):
    payload = json.dumps(event, ensure_ascii=False)
    r = compose_exec(
        "kafka",
        "sh",
        "-c",
        f"{KAFKA_BIN}/kafka-console-producer.sh --bootstrap-server localhost:9092 --topic {TOPIC}",
        stdin=payload,
    )
    return r.returncode == 0


def main():
    failures = []
    token = login()

    pid_a, pid_b = 1001, 1002
    before = sales_of([pid_a, pid_b])
    print(f"基线 sales_count: {before}")

    order = place_order(
        token, [{"productId": pid_a, "quantity": 2}, {"productId": pid_b, "quantity": 1}]
    )
    print(f"下单 {order['orderNo']}：{pid_a} x2、{pid_b} x1")

    expected = {pid_a: before[pid_a] + 2, pid_b: before[pid_b] + 1}

    def reached():
        return sales_of([pid_a, pid_b]) == expected

    if not wait_until(reached):
        reached_sales = sales_of([pid_a, pid_b])
        failures.append(f"销量未按件数累加：期望 {expected} 实际 {reached_sales}")
    else:
        print(f"✓ 销量按件数累加：{expected}")

    # 到这一步 Kafka 里最后一条应当是刚下这单的事件
    event = read_last_event()
    if not event:
        failures.append("读不到 Kafka 事件，无法验证重复投递")
    else:
        if event.get("payload", {}).get("orderNo") != order["orderNo"]:
            print("! Kafka 末条不是本次订单，跳过重复投递验证（有并发写入）")
        else:
            stable = sales_of([pid_a, pid_b])
            if not republish(event):
                failures.append("重投事件失败")
            else:
                time.sleep(5)
                after_dup = sales_of([pid_a, pid_b])
                if after_dup != stable:
                    failures.append(f"重复投递导致重复累加：{stable} -> {after_dup}")
                else:
                    print(f"✓ 重复投递未重复累加（eventId={event.get('eventId')}）")

    print()
    if failures:
        for f in failures:
            print("✗ " + f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())