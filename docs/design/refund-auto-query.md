# 退款自动查单（Refund Auto Query）

## 1. 问题

退款有三个落点：`REFUNDED`（退成了）、`FAILED`（重试到顶转人工）、`UNKNOWN`（渠道调用超时，不知道钱退没退）。

前两个有自动路径，`UNKNOWN` 没有。

- `RefundRetryJob` 的 `findRetryable` 只捞 `REQUIRED / REFUNDING`，看不见 `UNKNOWN`；
- `RefundService.execute` 碰到 `UNKNOWN` 直接拒绝（再打一次可能就是重复退款）；
- 剩下的唯一出口是人工去渠道后台确认，然后调 `POST /internal/refunds/{refundNo}/resolve`。

付款侧早就不是这么干的：`ChannelQueryGateway.queryPaid` + `PaymentQueryRunner` + `PaymentQueryJob`
让"回调丢了"的单能自己去问渠道把钱找回来。退款侧没有对应物，因为
`RefundGateway.refund(refundNo, paymentNo, amount)` **返回 void**——渠道连"这笔退款的流水号"都没回给过我们，
更别提查询接口。

### 现场证据

2026-12-17 本机栈重启后排查 `YichenRefundUnsettled`：

```
yichen_payment_refund_unsettled{application="yichen-payment-service"} = 6
```

库里 6 笔 `UNKNOWN`，`update_time` 全是 `2026-12-12 16:33`，`fail_reason` 都是「渠道超时 5000 毫秒」。
它们来自 `verify-refund.py` 在「渠道延迟被上一轮脚本留在 8 秒」时跑的几轮，之后没人收拾。
告警 `for: 30m`，于是这条 warning 在这个环境里响了 5 天——既没人能自动关掉它，
人工清单里也没法把这 6 笔和真实事故区分开。

## 2. 边界：什么能自动定性，什么不能

渠道查单只会给出两种确定答案：

| 渠道回什么 | 我们怎么落 | 理由 |
|---|---|---|
| 退款成功（带流水号与金额，且金额与退款单一致） | `REFUNDED` + `refund_time` | 钱确实动了，这是事实不是推测 |
| 退款失败（渠道明确拒绝/冲正） | `FAILED` | 钱确实没动，转人工重开 |
| 查不到这笔退款 | **保持 `UNKNOWN`** | 可能是还没落库、可能是渠道已清账。凭"查不到"判"没退"会重复退款 |
| 金额不一致 | **保持 `UNKNOWN`** 并 `log.error` | 宁可不动也不按错金额落定 |
| 查单本身抛异常/超时 | 跳过，下一轮再来 | 单笔异常不能影响整批，也不能算作定性结论 |

和付款侧 `PaymentQueryRunner` 的取舍一致：`ChannelTradeResult` 说"没付"就什么都不做，只有"付了且金额对得上"才动。

## 3. 设计

### 3.1 渠道侧记账（`MockRefundGateway`）

`MockRefundGateway` 现在什么都不记，只 sleep + log。改成**先记账、再慢返回**：

1. `mock-fail-times` 命中 → 抛异常，**不记账**（渠道拒绝，钱没动）；
2. 记账 `refundNo -> RefundTrade(tradeNo, amount, success=true)`；
3. `mock-delay-millis` 的 sleep 放最后。

顺序是这次改动的关键：渠道一旦受理，钱就动了；后面的慢返回只是"我们没听到"。
所以线程被 `future.cancel(true)` 打断时，账本里**必须**已经有这笔——
这才是现实里"退成功了但我们判成 `UNKNOWN`"的样子。反过来说，如果先 sleep 后记账，
模拟出来的 `UNKNOWN` 永远是"渠道没受理"，查单能定性这件事就验证不到。

新增 `RefundQueryGateway.queryRefund(refundNo)`，由同一个 `MockRefundGateway` 实现，
查询读的是同一本账，不存在两本账对不上的可能。

测试/脚本注入渠道侧结论用 `POST /internal/mock-channel/refund-trades/{refundNo}`，
与既有的 `POST /internal/mock-channel/trades/{paymentNo}` 对称。

### 3.2 执行体（`RefundQueryRunner`）

```
扫 UNKNOWN 且 update_time <= now - min-age-minutes
  → 逐笔 queryRefund
  → 按 §2 的表落定（走 RefundPersistService.resolveUnknown 的条件更新）
```

**按 `update_time` 倒序、不设游标。** 付款侧是"按 create_time 正序 + 游标"，因为它有时间窗
（超过 30 分钟的支付单不用查了），窗口内必须全部走一遍。退款侧不一样：`UNKNOWN` 不是终态但也没有窗口，
一个不设游标的"正序 + limit"会让最老的一批查不到的单永久占住窗口，新超时的单永远排不上——
这正是第八十轮在 `PaymentQueryRunner` 上踩过的坑（1784 条积压里最新的排在最后）。
倒序还有个业务上的好处：刚超时的单在渠道侧最可能查到，老单本来就该交给人看清单。

**不设游标的并发安全**：`UNKNOWN` 正常情况下应该是 0，量级决定了不需要分页状态。定时任务与手工
`POST /internal/refunds/query/run` 撞在一起时，两边的落定都走 `AND status='UNKNOWN'` 的条件更新，
只有一方能改成功，另一方的 `scanned` 会白跑一次但不会写错状态。

预算沿用既有口径：`batch-size` × `max-batches` 为单轮上限，`max-duration-millis` 为硬预算，
每条之前检查预算，超了就 `truncated`。

### 3.3 参数与入口

| 配置 | 默认 | 说明 |
|---|---|---|
| `yichen.payment.refund.query.enabled` | `true` | 关掉定时任务，手工入口仍可用 |
| `yichen.payment.refund.query.initial-delay` | `90s` | 错开 `RefundRetryJob`（60s）和 `PaymentQueryJob`（45s） |
| `yichen.payment.refund.query.interval` | `120s` | |
| `yichen.payment.refund.query.min-age-minutes` | `5` | 刚超时的单先别动，避免和人工收尾抢 |
| `yichen.payment.refund.query.batch-size` | `50` | |
| `yichen.payment.refund.query.max-batches` | `4` | 单轮上限 200 笔 |
| `yichen.payment.refund.query.max-duration-millis` | `20000` | |

手工入口：`POST /internal/refunds/query/run`（内部头 `X-Internal-Key`）。

### 3.4 指标

- `yichen_payment_refund_query_runs_total`
- `yichen_payment_refund_query_scanned_total`
- `yichen_payment_refund_query_total{result=refunded|failed|not_found|error}`

`not_found` 单独一档，是因为它才是"需要人继续看"的那一档；`refunded` 是这条链真正在干活。

## 4. 不做

- 不加 `query_count` 列：查单次数不参与任何决策，加列等于给以后的人留一个"看起来有用"的字段。
- 不做多轮退款的流水合并：本系统退款单按 `order_no` 唯一，不存在同一单多次退款。
- 不自动把 `not_found` 判死。钱的事只能靠确定答案，不能靠"查不到"。
- 不改 `UNKNOWN` 的语义，也不改 `resolveUnknown` 的人工入口；自动查单只是**多了一条路径**，
  不是替代人工。

## 5. 验收

1. `scripts/verify-refund-query.py`：造 4 笔 `UNKNOWN`（成功/失败/查不到/金额不一致），跑一轮，
   逐笔核对落点，并核对 `result` 指标与 gauge 回落。
2. 负向：删掉 runner 里的金额一致性判断重建 payment → 金额不一致那笔被误落成 `REFUNDED`，脚本必须红。
3. `RefundQueryRunnerTest` 单测覆盖 §2 五行 + 预算掐断 + 单笔异常隔离。
4. `MockRefundGatewayTest` 覆盖"受理即记账、慢返回被打断也不影响账本"。
