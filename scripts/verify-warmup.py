#!/usr/bin/env python3
"""生产者预热验证：Kafka 不可用时服务要能起，Kafka 恢复后第一笔事件不能丢。

背景：`KafkaTemplate` 是懒初始化的，首条消息才建连接、拉元数据，而 `max.block.ms` 只有 500ms
（为了让 Kafka 挂掉时别拖慢下单），首次拉元数据经常超时——所以「服务重启后的第一笔支付」事件
会发失败，订单停在 PENDING_PAYMENT 等对账补。

以前的预热是启动时同步试 3 次就放弃。服务比 Kafka 先起来时这 3 次必然全失败，
producer 一直冷着，**Kafka 恢复之后也没有人再试**，第一笔消息照样丢。
现在改成后台线程退避重试到成功，这个脚本守的就是这条。

用法：
    python3 scripts/verify-warmup.py
"""

import hashlib
import hmac
import json
import subprocess
import sys
import time
import urllib.request
import uuid

GATEWAY = "http://127.0.0.1:8088"
SECRET = "yichen-callback-secret-mock"
COMPOSE = ("docker", "compose", "-f", "deploy/docker-compose.yml")


def compose(*args, timeout=180):
    return subprocess.run([*COMPOSE, *args], capture_output=True, text=True, timeout=timeout)


def container_state(service):
    idr = compose("ps", "-q", service)
    cid = idr.stdout.strip()
    if not cid:
        return None, None
    out = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Status}} {{.State.Health.Status}}", cid],
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.strip()
    parts = out.split()
    return parts[0], (parts[1] if len(parts) > 1 else "")


def wait_healthy(service, timeout=150):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, health = container_state(service)
        if status == "running" and health == "healthy":
            return True
        if status in (None, "exited", "restarting"):
            return False
        time.sleep(2)
    return False


def logs_since(service, minutes=5):
    return compose("logs", "--since", f"{minutes}m", service).stdout + compose(
        "logs", "--since", f"{minutes}m", service
    ).stderr


def http(method, path, body=None, token=None, timeout=30):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(GATEWAY + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def login():
    for _ in range(15):
        try:
            return http("POST", "/api/auth/login", {"username": "admin", "password": "admin123"})["data"][
                "accessToken"
            ]
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
    return None


def topic_offset(topic):
    r = compose(
        "exec",
        "-T",
        "kafka",
        "/opt/kafka/bin/kafka-get-offsets.sh",
        "--bootstrap-server",
        "localhost:9092",
        "--topic",
        topic,
        "--time",
        "-1",
    )
    out = r.stdout.strip()
    return int(out.split(":")[-1]) if out else -1


def pay_order(token):
    order = http("POST", "/api/orders", {"items": [{"productId": 1003, "quantity": 1}]}, token)["data"]
    pn = order["paymentNo"]
    amount = "%.2f" % order["totalAmount"]
    ts = str(int(time.time() * 1000))
    nonce = uuid.uuid4().hex[:16]
    trade = "MOCK" + uuid.uuid4().hex[:12].upper()
    canonical = "\n".join(["mock", pn, trade, amount, "SUCCESS", ts, nonce])
    sig = hmac.new(SECRET.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    body = {
        "paymentNo": pn,
        "channelTradeNo": trade,
        "amount": order["totalAmount"],
        "status": "SUCCESS",
        "timestamp": int(ts),
        "nonce": nonce,
    }
    req = urllib.request.Request(GATEWAY + "/api/payments/callback/mock", data=json.dumps(body).encode())
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Pay-Signature", sig)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return order["orderNo"], json.loads(resp.read())["code"]


def main():
    problems = []

    # 1. 停 Kafka，重启 payment：预热必然失败，但服务必须照样起来
    print("停 Kafka，重启 payment-service…")
    compose("stop", "kafka")
    compose("up", "-d", "--no-deps", "--force-recreate", "payment-service")

    if not wait_healthy("payment-service", timeout=150):
        status, health = container_state("payment-service")
        problems.append(f"Kafka 停着时 payment 起不来（status={status} health={health}）")
        print("✗ " + problems[-1])
        compose("start", "kafka")
        return 1
    print("✓ Kafka 停着，payment 仍起来了（healthy）")

    log = logs_since("payment-service", 3)
    if "预热失败" not in log:
        problems.append("没看到预热失败的日志，可能预热根本没跑")
    else:
        print("✓ 已记录预热失败，转入后台重试")

    # 2. 起 Kafka，等后台预热自己恢复
    print("恢复 Kafka…")
    compose("start", "kafka")
    if not wait_healthy("kafka", timeout=150):
        problems.append("Kafka 恢复后没到 healthy")
        print("✗ " + problems[-1])
        return 1

    deadline = time.time() + 120
    warmed = False
    while time.time() < deadline:
        if "预热成功" in logs_since("payment-service", 5):
            warmed = True
            break
        time.sleep(5)
    if not warmed:
        problems.append("Kafka 已恢复 120 秒，后台预热仍未成功")
        print("✗ " + problems[-1])
    else:
        print("✓ 后台预热已自动恢复（未重启服务）")

    # 3. 恢复后的第一笔支付，事件必须真的发出去
    token = login()
    if not token:
        problems.append("拿不到 token")
        return 1

    before = topic_offset("yichen-payment-succeeded")
    order_no, code = pay_order(token)
    time.sleep(3)
    after = topic_offset("yichen-payment-succeeded")

    if code != 200:
        problems.append(f"支付回调返回 {code}")
    if after != before + 1:
        problems.append(f"恢复后第一笔支付事件丢了（offset {before} -> {after}，期望 +1）")
    else:
        print(f"✓ 恢复后第一笔支付事件已发出 orderNo={order_no} offset {before} -> {after}")

    if "事件发送失败" in logs_since("payment-service", 3):
        problems.append("日志里有「事件发送失败」")

    print()
    if problems:
        for p in problems:
            print("✗ " + p)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())