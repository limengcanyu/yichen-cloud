#!/usr/bin/env python3
"""死信队列（DLT）链路验证：失败的消息真的进 <topic>.DLT，replay-dlt.sh 真的能把它救回来。

为什么这条链路必须实跑：

1. Spring Kafka 的 DeadLetterPublishingRecoverer **默认后缀是 `-dlt`**，不是 `.DLT`。
   写法差一个字符，消息就进了另一个 topic，而 replay-dlt.sh 读 `.DLT` 会读到空、
   打印「没有待重放的消息」然后正常退出——看起来像"从来没失败过"。
2. 没配错误处理器时，消息重试 9 次后被直接丢弃（只有一条 warn 日志），
   业务侧表现为"销量少算"，不会报错。

验证的三件事：
  A. 一条消费不了的消息，真的落进 yichen-payment-succeeded.DLT；
  B. 一条合法但"当时处理失败"的消息放在 DLT 里，跑 replay-dlt.sh 后订单真的变 PAID；
  C. Kafka 不会因为重放就从 DLT 删消息（脚本注释里承诺过，验一下）。

用法：
    python3 scripts/verify-dlt.py
    python3 scripts/verify-dlt.py --base http://127.0.0.1:8088
"""

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

KAFKA_CONTAINER = "yichen-cloud-kafka-1"
KAFKA_BIN = "/opt/kafka/bin"
BOOTSTRAP = "localhost:9092"
TOPIC = "yichen-payment-succeeded"
DLT_TOPIC = TOPIC + ".DLT"
ORDER_TOPIC = "yichen-order-created"
ORDER_DLT_TOPIC = ORDER_TOPIC + ".DLT"

failures = []


def http(method, url, token=None, body=None, headers=None, timeout=15):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as ex:
        raw = ex.read().decode("utf-8")
        try:
            return ex.code, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return ex.code, {"raw": raw}


def kafka_produce(topic, lines):
    """往 topic 投消息。topic 不存在时 broker 会自动创建（auto.create.topics.enable 默认开）。"""
    payload = "\n".join(lines) + "\n"
    result = subprocess.run(
        ["docker", "exec", "-i", KAFKA_CONTAINER,
         KAFKA_BIN + "/kafka-console-producer.sh",
         "--bootstrap-server", BOOTSTRAP, "--topic", topic],
        input=payload, capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError("投递失败: " + result.stderr.strip()[:300])


def kafka_read(topic, timeout_ms=6000):
    """读 topic 全部消息。topic 不存在时返回空列表（不抛异常，方便当基线用）。"""
    result = subprocess.run(
        ["docker", "exec", "-i", KAFKA_CONTAINER,
         KAFKA_BIN + "/kafka-console-consumer.sh",
         "--bootstrap-server", BOOTSTRAP, "--topic", topic,
         "--from-beginning", "--timeout-ms", str(timeout_ms)],
        capture_output=True, text=True, timeout=timeout_ms / 1000 + 30,
    )
    # topic 不存在时 kafka 会报 UNKNOWN_TOPIC_OR_PARTITION 并以非 0 退出
    return [line for line in result.stdout.splitlines() if line.strip()]


def login(base):
    status, body = http("POST", base + "/api/auth/login",
                        body={"username": "admin", "password": "admin123"})
    if status != 200 or not body or body.get("code") != 200:
        raise RuntimeError("登录失败 %s %s" % (status, body))
    return body["data"]["accessToken"]


def create_order(base, token):
    status, body = http("POST", base + "/api/orders", token=token,
                        body={"items": [{"productId": 1001, "quantity": 1}]},
                        headers={"X-Idempotency-Key": "dlt-" + uuid.uuid4().hex})
    if status != 200 or not body or body.get("code") != 200:
        raise RuntimeError("下单失败 %s %s" % (status, body))
    return body["data"]


def order_status(base, token, order_no):
    status, body = http("GET", "%s/api/orders/%s" % (base, order_no), token=token)
    if status != 200 or not body:
        return None
    return body.get("data", {}).get("status")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8088")
    args = parser.parse_args()

    token = login(args.base)

    # ---------- A. 消费不了的消息必须进 DLT ----------
    print("\nA. 投一条解析不了的消息 %s，看它是否落进 %s" % (TOPIC, DLT_TOPIC))
    marker = "bad-json-" + uuid.uuid4().hex
    baseline = kafka_read(DLT_TOPIC)
    print("  DLT 基线条数 %d" % len(baseline))
    kafka_produce(TOPIC, [marker])

    landed = False
    for _ in range(10):
        time.sleep(2)
        current = kafka_read(DLT_TOPIC)
        if any(marker in line for line in current):
            landed = True
            print("  已进 DLT（%d 秒），当前 DLT 共 %d 条" % (2, len(current)))
            break
    if not landed:
        failures.append("A: 消息没进 %s。要么错误处理器没生效，要么后缀不是 .DLT" % DLT_TOPIC)
        print("  [FAIL] 20 秒内没在 %s 里看到这条消息" % DLT_TOPIC)
        return 1

    # ---------- B. 合法消息放在 DLT 里，重放后订单必须变 PAID ----------
    print("\nB. 造一条合法事件直接放进 DLT（模拟「当时处理失败」），重放后订单应变 PAID")
    order = create_order(args.base, token)
    order_no = order["orderNo"]
    print("  下单 %s，当前状态 %s" % (order_no, order["status"]))
    if order["status"] != "PENDING_PAYMENT":
        failures.append("B: 新订单状态应为 PENDING_PAYMENT，实际 %s" % order["status"])
        return 1

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    event = {
        "eventId": uuid.uuid4().hex,
        "eventType": "PAYMENT_SUCCEEDED",
        "bizKey": order_no,
        "occurredAt": now,
        "payload": {
            "paymentNo": "MOCK-DLT-" + uuid.uuid4().hex[:8],
            "orderNo": order_no,
            "amount": 99.00,
            "paidAt": now,
        },
    }
    kafka_produce(DLT_TOPIC, [json.dumps(event, ensure_ascii=False)])
    print("  已放入 DLT，重放前订单状态 %s" % order_status(args.base, token, order_no))
    if order_status(args.base, token, order_no) != "PENDING_PAYMENT":
        failures.append("B: 只放进 DLT 不该改变订单状态")

    print("\n  执行 scripts/replay-dlt.sh %s" % TOPIC)
    replay = subprocess.run(
        ["bash", "scripts/replay-dlt.sh", TOPIC],
        capture_output=True, text=True, timeout=180,
    )
    print("  " + replay.stdout.strip().replace("\n", "\n  "))
    if replay.returncode != 0:
        failures.append("B: replay-dlt.sh 退出码 %d: %s" % (replay.returncode, replay.stderr.strip()[:300]))

    final = None
    deadline = time.time() + 40
    while time.time() < deadline:
        final = order_status(args.base, token, order_no)
        if final == "PAID":
            break
        time.sleep(2)
    if final == "PAID":
        print("  订单已变 PAID，重放救回成功")
    else:
        failures.append("B: 重放后 40 秒订单仍是 %s，死信没能救回来" % final)
        print("  [FAIL] 重放后订单状态 %s" % final)

    # ---------- C. 重放不会从 DLT 删消息 ----------
    print("\nC. 重放后 DLT 里的消息应该还在（Kafka 不会因为被消费就删）")
    after = kafka_read(DLT_TOPIC)
    if any(marker in line for line in after):
        print("  仍在，共 %d 条——重复执行会重复投递，靠消费端 eventId 幂等兜底" % len(after))
    else:
        failures.append("C: 重放后 DLT 里的消息消失了，脚本注释里的前提不成立")

    # ---------- D. product 侧也得有死信 ----------
    # 错误处理器放在公共模块之后，两个消费者都该生效。第三十三轮只给 order 配了，
    # product 一直在裸奔——它失败的事件会重试 9 次后静默消失。
    print("\nD. product 消费的 %s 也要有死信" % ORDER_TOPIC)
    marker2 = "bad-json-" + uuid.uuid4().hex
    kafka_produce(ORDER_TOPIC, [marker2])
    landed2 = False
    for _ in range(10):
        time.sleep(2)
        if any(marker2 in line for line in kafka_read(ORDER_DLT_TOPIC)):
            landed2 = True
            print("  已进 %s" % ORDER_DLT_TOPIC)
            break
    if not landed2:
        failures.append("D: product 侧 20 秒内没有死信，错误处理器可能没生效")
        print("  [FAIL] 没在 %s 里看到这条消息" % ORDER_DLT_TOPIC)

    print()
    if failures:
        for f in failures:
            print("[FAIL] " + f)
        return 1
    print("[PASS] 两个消费者都有死信 / 重放能救回订单 / 重放不删消息")
    return 0


if __name__ == "__main__":
    sys.exit(main())