#!/usr/bin/env python3
"""下单响应预算：慢在各段加起来之前就中止，而不是让网关先 504。

背景（第七十四轮补的负向暴露的既有缺陷）：网关 `response-timeout` 是 15 秒，order 的
下单是同步编排（查商品 → 扣库存 → 落单 → 建支付单 → 发事件），每段都有自己的超时、
但加起来没有上限。实测把 Kafka 的 `max.block.ms` 调到 60000 后：5 单全部 15 秒返回 504，
**而 order 在后台把 5 单都做完了、库存也扣了** —— 用户看到失败、系统却成功。

这轮做了两件事：

1. `ORDER_CREATED` 事件改成异步投递（`OrderEventDispatcher`），请求线程不再被
   `KafkaTemplate.send()` 按 `max.block.ms` 阻塞；
2. 下单加响应预算（`yichen.order.create-budget`，默认 10s < 网关 15s），
   在查商品 / 扣库存 / 建支付单之前各查一次剩余量，不够就在**还能收手的地方**中止。

这个脚本守的是第 2 条。预算从 Nacos 热读，所以验的时候不需要重启服务：

    A 基线：下单 200，耗时 < 3 秒
    B 预算改 1ms：下单返回 503，文案说明是预算不足
    C 被中止的请求没有留下订单（订单数增量 == 成功下单数）
    D 被中止的请求没有扣库存（库存回到基线）
    E 指标 yichen_order_create_budget_exhausted_total 有增长
    F 配置恢复后：下单 200 恢复
    G 恢复后耗时仍 < 3 秒

用法：
    python3 scripts/verify-order-budget.py
"""

import json
import re
import subprocess
import uuid
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GATEWAY = "http://127.0.0.1:8088"
NACOS = "http://127.0.0.1:8848"
PROM = "http://127.0.0.1:9090"
DATA_ID = "yichen-order-service.yaml"
GROUP = "YICHEN"
TENANT = "public"
COMPOSE = ("docker", "compose", "-f", "deploy/docker-compose.yml")

BUDGET_KEY = "yichen.order.create-budget"
PRODUCT_ID = 1002

results = []


def ok(name, detail=""):
    results.append((True, name, detail))
    print("[PASS] {} — {}".format(name, detail))


def bad(name, detail=""):
    results.append((False, name, detail))
    print("[FAIL] {} — {}".format(name, detail))
    print("::error::{} — {}".format(name, detail))


def http(method, url, body=None, token=None, timeout=60, raw=False, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, (text if raw else json.loads(text))
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8")
        try:
            return e.code, (text if raw else json.loads(text))
        except json.JSONDecodeError:
            return e.code, text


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


def read_nacos_config():
    q = urllib.parse.urlencode({"dataId": DATA_ID, "group": GROUP, "tenant": TENANT})
    st, body = http("GET", "{}/nacos/v1/cs/configs?{}".format(NACOS, q), raw=True)
    if st == 200 and body and "config data not exist" not in body:
        return body
    return None


def publish_nacos_config(content):
    form = urllib.parse.urlencode(
        {"dataId": DATA_ID, "group": GROUP, "tenant": TENANT, "type": "yaml", "content": content}
    )
    req = urllib.request.Request(
        "{}/nacos/v1/cs/configs".format(NACOS), data=form.encode("utf-8"), method="POST"
    )
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8").strip()


def login():
    for _ in range(15):
        st, body = http("POST", "{}/api/auth/login".format(GATEWAY), {"username": "admin", "password": "admin123"})
        if st == 200:
            return body["data"]["accessToken"]
        time.sleep(0.5)
    return None


def unique_key(name):
    """幂等键必须每次不同：下单成功后锁不释放（10 分钟），脚本重跑会撞 409。"""
    return "{}-{}".format(name, uuid.uuid4().hex[:8])


def place_order(token, key, timeout=60):
    started = time.time()
    try:
        st, body = http(
            "POST",
            "{}/api/orders".format(GATEWAY),
            {"items": [{"productId": PRODUCT_ID, "quantity": 1}]},
            token,
            timeout=timeout,
            headers={"X-Idempotency-Key": key},
        )
    except Exception as ex:  # noqa: BLE001  超时/连接断都要能落到断言里，不能直接崩
        return 0, {"message": str(ex)}, (time.time() - started) * 1000
    return st, body, (time.time() - started) * 1000


def cancel(token, order_no):
    try:
        http("POST", "{}/api/orders/{}/cancel".format(GATEWAY, order_no), {}, token, timeout=30)
    except Exception:  # noqa: BLE001  清理失败由后面的库存断言兜
        pass


def stock():
    return int(mysql("select available from yichen_inventory.t_inventory where product_id = {};".format(PRODUCT_ID)))


def order_count():
    return int(mysql("select count(*) from yichen_order.t_order;"))


def exhausted_metric():
    q = urllib.parse.urlencode({"query": 'sum(yichen_order_create_budget_exhausted_total{application="yichen-order-service"})'})
    st, body = http("GET", "{}/api/v1/query?{}".format(PROM, q))
    if st != 200:
        return 0.0
    result = (body.get("data") or {}).get("result") or []
    if not result:
        return 0.0
    return float(result[0]["value"][1])


def inject_budget(content, value):
    """在 Nacos 配置里把 create-budget 设成 value，其余内容与 timeout-minutes 都保留。"""
    if re.search(r"(?m)^\s+create-budget:", content):
        return re.sub(r"(?m)^\s+create-budget:.*$", "    create-budget: " + value, content, count=1)
    m = re.search(r"(?m)^(\s+timeout-minutes:.*)$", content)
    if m:
        return content[: m.end()] + "\n    create-budget: " + value + content[m.end() :]
    return content.rstrip("\n") + "\n" + "yichen:\n  order:\n    create-budget: " + value + "\n"


def wait_until(probe, timeout, interval=1.0):
    start = time.time()
    detail = ""
    while True:
        good, detail = probe()
        if good or time.time() - start >= timeout:
            return good, detail, time.time() - start
        time.sleep(interval)


def main():
    token = login()
    if not token:
        bad("登录", "15 次仍未拿到 token")
        return finish()

    original = read_nacos_config()
    print("Nacos 原有配置：")
    print(original if original else "（无）")

    # 先下一单预热（不计入）：order 刚启动时 Feign、Nacos 客户端都是冷的，
    # 首单实测 2.6 秒，拿它当基线等于在测环境（同 verify-mq-down.py 的教训）
    st, body, _ = place_order(token, unique_key("budget-warmup"))
    if st == 200:
        cancel(token, body["data"]["orderNo"])
    time.sleep(1)

    # A 基线：预算没被动过时，下单是快的
    st, body, cost = place_order(token, unique_key("budget-base"))
    if st != 200:
        bad("A 基线下单", "status={} {}".format(st, body.get("message", "")))
        return finish()
    base_no = body["data"]["orderNo"]
    (ok if cost < 3000 else bad)("A 基线下单", "status=200 {:.0f}ms".format(cost))
    cancel(token, base_no)

    metric_before = exhausted_metric()
    stock_before = stock()
    orders_before = order_count()
    print("基线：库存={} 订单数={} 预算耗尽计数={}".format(stock_before, orders_before, metric_before))

    base_content = original if original else "yichen:\n  order:\n    timeout-minutes: 15\n"
    succeeded = []
    aborted = 0
    detail = ""
    try:
        publish_nacos_config(inject_budget(base_content, "1ms"))
        print("已把 {} 改成 1ms，等它生效…".format(BUDGET_KEY))

        # 预算生效要靠配置推送，可能有一两秒延迟；每单都换一个幂等键，避免上一单的锁挡住下一单
        for i in range(20):
            st, body, cost = place_order(token, unique_key("budget-tight"))
            message = body.get("message", "") if isinstance(body, dict) else str(body)
            if st == 200:
                succeeded.append(body["data"]["orderNo"])
                cancel(token, succeeded[-1])
                time.sleep(1)
                continue
            detail = "status={} {} ({:.0f}ms, 第 {} 次)".format(st, message, cost, i + 1)
            aborted += 1
            break

        if aborted and "预算" in detail and "503" in detail:
            ok("B 预算不足时主动 503", detail)
        else:
            bad("B 预算不足时主动 503", detail or "20 次下单全部成功，预算没有生效")

        # 被中止的请求不该留下单：订单数增量必须等于"成功下了又被取消"的数量
        time.sleep(2)
        orders_after = order_count()
        delta = orders_after - orders_before
        expect = len(succeeded)
        (ok if delta == expect else bad)(
            "C 中止的请求没有留下订单",
            "订单数 +{}，成功下单 {} 笔（多出来的就是「看到失败却落了单」）".format(delta, expect),
        )

        # 库存：成功的单都取消了，回补可能要几秒
        def stock_back():
            current = stock()
            return current == stock_before, "库存 {} → {}（基线 {}）".format(stock_before, current, stock_before)

        good, stock_detail, cost = wait_until(stock_back, 30, interval=2)
        (ok if good else bad)("D 中止的请求没有扣库存", "{}, 等了 {:.0f} 秒".format(stock_detail, cost))

        def metric_up():
            current = exhausted_metric()
            return current > metric_before, "{} → {}（Prometheus）".format(metric_before, current)

        good, metric_detail, cost = wait_until(metric_up, 60, interval=3)
        (ok if good else bad)(
            "E 预算耗尽计数增长", "{}, 等了 {:.0f} 秒".format(metric_detail, cost)
        )
    finally:
        # 恢复时一律重新发布一份**不含 create-budget** 的内容，而不是删掉整个 dataId：
        # 客户端对"配置被删除"不一定触发刷新，Environment 里会留着 1ms，
        # 于是恢复之后下单还是 503（CI 上就这么红的，本地因为 original 非空所以没暴露）。
        restore = original if original is not None else "yichen:\n  order:\n    timeout-minutes: 15\n"
        publish_nacos_config(restore)
        print("已恢复 Nacos 配置（不含 create-budget）")

    # F/G 恢复后要能正常下单，且还是快的——证明预算只是把慢请求拦在安全点，没把链路改坏
    recovered = False
    detail = ""
    # 配置推送有延迟，给 30 秒；还是不行就把 Nacos 现状打出来
    for i in range(20):
        st, body, cost = place_order(token, unique_key("budget-restore"))
        if st != 200:
            detail = "status={} {}".format(st, body.get("message", ""))
        if st == 200:
            recovered = True
            detail = "status=200 {:.0f}ms".format(cost)
            cancel(token, body["data"]["orderNo"])
            break
        time.sleep(1.5)
    if recovered:
        ok("F 配置恢复后下单正常", detail)
        (ok if cost < 3000 else bad)("G 恢复后耗时正常", "{:.0f}ms".format(cost))
    else:
        bad(
            "F 配置恢复后下单正常",
            "{}；当前 Nacos：{}".format(detail or "20 次都没成功", (read_nacos_config() or "（空）").replace("\n", " | ")),
        )
        bad("G 恢复后耗时正常", "F 未通过，跳过")

    return finish()


def finish():
    print()
    failed = [r for r in results if not r[0]]
    print("结果: {}/{} 通过".format(len(results) - len(failed), len(results)))
    if failed:
        for _, name, detail in failed:
            print("  失败: {} — {}".format(name, detail))
        sys.exit(1)


if __name__ == "__main__":
    main()