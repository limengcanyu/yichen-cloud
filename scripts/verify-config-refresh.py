#!/usr/bin/env python3
"""配置热刷新验证：改 Nacos 里的超时阈值，不重启服务，关单任务必须下一轮就用新值。

这条链路以前是断的。`spring.config.import` 写着 `refreshEnabled=true`，Nacos 改配置时日志里
也确实打印 `Refresh keys changed: [yichen.order.timeout-minutes]`——Environment 更新了。
但 `OrderTimeoutCloseJob` 把阈值注入到构造器的 final 字段里，bean 不会因为配置变更重建，
所以字段永远是启动那一刻的值：**看起来刷新成功，实际要重启才生效**。

修法是把阈值改成每轮从 Environment 现读。这个脚本守的就是它，并且必须证明"没重启"——
否则重启后读到新值也能让断言通过，那测的就不是热刷新了。

用法：
    python3 scripts/verify-config-refresh.py
"""

import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GATEWAY = "http://127.0.0.1:8088"
NACOS = "http://127.0.0.1:8848"
DATA_ID = "yichen-order-service.yaml"
GROUP = "YICHEN"
TENANT = "public"
COMPOSE = ("docker", "compose", "-f", "deploy/docker-compose.yml")

CONFIG_KEY = "yichen.order.timeout-minutes"


def http(method, url, body=None, token=None, timeout=60, raw=False):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, (text if raw else json.loads(text))
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8")


def mysql(sql):
    r = subprocess.run(
        [*COMPOSE, "exec", "-T", "mysql", "mysql", "-uroot", "-pyichen123456", "-N", "-B", "-e", sql],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError("查库失败: " + r.stderr.strip())
    return r.stdout.strip()


def container_started_at(service):
    idr = subprocess.run(
        [*COMPOSE, "ps", "-q", service], capture_output=True, text=True, timeout=60
    )
    cid = idr.stdout.strip()
    if not cid:
        raise RuntimeError(f"找不到容器 {service}")
    ins = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.StartedAt}}", cid],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return ins.stdout.strip()


def read_nacos_config():
    q = urllib.parse.urlencode({"dataId": DATA_ID, "group": GROUP, "tenant": TENANT})
    st, body = http("GET", f"{NACOS}/nacos/v1/cs/configs?{q}", raw=True)
    if st == 200 and body and "config data not exist" not in body:
        return body
    return None


def publish_nacos_config(content):
    form = urllib.parse.urlencode(
        {"dataId": DATA_ID, "group": GROUP, "tenant": TENANT, "type": "yaml", "content": content}
    )
    req = urllib.request.Request(
        f"{NACOS}/nacos/v1/cs/configs", data=form.encode("utf-8"), method="POST"
    )
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8").strip()


def delete_nacos_config():
    q = urllib.parse.urlencode({"dataId": DATA_ID, "group": GROUP, "tenant": TENANT})
    req = urllib.request.Request(f"{NACOS}/nacos/v1/cs/configs?{q}", method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read().decode("utf-8").strip()
    except urllib.error.HTTPError:
        return "already-gone"


def login():
    for _ in range(15):
        st, body = http("POST", f"{GATEWAY}/api/auth/login", {"username": "admin", "password": "admin123"})
        if st == 200:
            return body["data"]["accessToken"]
        time.sleep(0.5)
    return None


def place_order(token):
    st, body = http(
        "POST",
        f"{GATEWAY}/api/orders",
        {"items": [{"productId": 1002, "quantity": 1}]},
        token,
        )
    if st != 200:
        raise RuntimeError(f"下单失败 {st} {body}")
    return body["data"]["orderNo"]


def order_status(order_no):
    return mysql(f"select status from yichen_order.t_order where order_no='{order_no}'").strip()


def main():
    problems = []
    started_before = container_started_at("order-service")
    original = read_nacos_config()
    print(f"order-service 启动于 {started_before}")
    print(f"Nacos 里原有配置：{'有' if original else '无'}")

    order_no = None
    try:
        # 1. 把阈值改成 1 分钟（生产默认 15）
        publish_nacos_config("yichen:\n  order:\n    timeout-minutes: 1\n")
        print("已发布配置：timeout-minutes=1")

        token = login()
        if not token:
            problems.append("拿不到 token")
            raise SystemExit(1)

        # 2. 造一单，并把创建时间挪到 3 分钟前——超过 1 分钟阈值，但远没到 15 分钟
        order_no = place_order(token)
        mysql(
            "update yichen_order.t_order set create_time = now() - interval 3 minute "
            f"where order_no='{order_no}'"
        )
        print(f"造单 {order_no}，create_time 挪到 3 分钟前")

        # 3. 等关单任务跑到这一单。interval 60s + initial-delay 45s。
        #    关单任务每轮只处理 50 单且按 id 升序取，前面的用例会留下待支付订单，
        #    所以目标订单可能排在几批之后——预算给到 240 秒，同时打印队列深度，
        #    下次再超时能一眼看出是"配置没生效"还是"排在队尾没轮到"。
        deadline = time.time() + 240
        closed = False
        last_report = 0.0
        while time.time() < deadline:
            if order_status(order_no) == "CANCELLED":
                closed = True
                break
            now = time.time()
            if now - last_report >= 30:
                try:
                    target_id = int(mysql(
                        f"select id from yichen_order.t_order where order_no='{order_no}';"
                    ))
                    behind = int(mysql(
                        "select count(*) from yichen_order.t_order "
                        f"where status='PENDING_PAYMENT' and id < {target_id} "
                        "and create_time < now() - interval 1 minute;"
                    ))
                    print(f"  等待中：队列里比目标更老的待支付订单 {behind} 单"
                          f"（关单任务每轮只处理 50 单）")
                except Exception as exc:  # noqa: BLE001
                    print(f"  等待中：查队列深度失败 {exc}")
                last_report = now
            time.sleep(5)

        if not closed:
            problems.append(
                f"阈值改成 1 分钟后，3 分钟前的订单仍未被关（状态 {order_status(order_no)}），"
                "说明配置没有热生效"
            )
        else:
            print(f"✓ 阈值 1 分钟已生效，订单被关单任务关闭（未重启服务）")

        # 4. 关键断言：整个过程中容器不能重启过，否则测的就不是热刷新
        started_after = container_started_at("order-service")
        if started_after != started_before:
            problems.append(
                f"order-service 在验证过程中重启了（{started_before} -> {started_after}），"
                "无法证明是热刷新"
            )
        else:
            print("✓ 容器全程未重启，确认为配置热刷新")

    finally:
        # 5. 恢复配置：原来没有就删掉，别给后面的用例留下 1 分钟超时
        if original is None:
            delete_nacos_config()
            print("已删除验证用的 Nacos 配置（原本不存在）")
        else:
            publish_nacos_config(original)
            print("已恢复原有 Nacos 配置")
        if order_no:
            print(f"验证单 {order_no} 状态：{order_status(order_no)}")

    print()
    if problems:
        for p in problems:
            print("✗ " + p)
            # CI 的步骤日志要 admin 权限才拉得到，annotation 是唯一可靠的回读通道
            print(f"::error::配置热刷新 {p}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())