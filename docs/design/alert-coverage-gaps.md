# 告警的名字不能超过它能发现的范围

## 1. 两个"名字比能力大"的告警

现有规则里有两处，告警的措辞承诺了它做不到的事：

**`YichenOrderEventOutboxDead`** —「有发不出去的订单事件」，
`expr: max by (application) (yichen_order_event_outbox_dead) > 0`，`for: 5m`。

问题在 `dead` 是怎么涨起来的：只有**中继跑着、投递失败、重试用尽**才会置 `DEAD`（见
`OrderEventOutboxService.markSentOrDead`）。如果中继自己停了（线程没起、被 `enabled=false` 关掉、
`@EnableScheduling` 漏掉——第七十九轮就真出过这事），`DEAD` 永远不涨，这条规则一声不响。
而"事件不再投递"最可能的原因恰恰是中继停了。

更矛盾的是：`pending` 指标一直都在（`yichen_order_event_outbox_pending`），从第七十几轮就有，
**从来没有规则用它**。写规则的人只看了一眼"哪个数看起来更像故障"。

**`YichenRefundUnsettled`** —「有悬着的退款单」，统计的是 `UNKNOWN + FAILED`。

漏掉的是 `REFUNDING`：`RefundRetryJob` 停掉之后，一张单连续几轮没被捞到就一直停在 `REFUNDING`，
既不是 `UNKNOWN` 也不是 `FAILED`，这两条规则都看不到它。而"退款重试任务停了"是用户钱拿不回来
的直接原因，比悬单更该被叫醒。

## 2. 设计

只补两处，不新建机制：

| 新增 | 形式 | 为什么这个阈值 |
|---|---|---|
| `YichenOrderEventOutboxBacklog` | `max by (application) (yichen_order_event_outbox_pending) > 0`，`for: 15m` | 正常下单也会有短暂 pending（中继 5 秒一轮、Kafka 抖动）。15 分钟不归零已经不是抖动 |
| `YichenRefundInflightStuck` | 新 gauge `yichen_payment_refund_inflight`（`REQUIRED + REFUNDING`）`> 0`，`for: 30m` | 退款单正常在 1 分钟内走完（重试任务 60 秒一轮）。30 分钟不动就是停了 |

`inflight` 直接加到现有的 `RefundBacklogMetrics` 里，和 `unsettled` 共用一个 30 秒刷新——
两个数一个查 `UNKNOWN + FAILED`、一个查 `REQUIRED + REFUNDING`，同一张表的两半，
分开刷新只会让看板上两个数字对不上时刻。

**不做**：不给每个定时任务加心跳。十一个任务各加一条规则，阈值各不相同，
真正的共性（"这批数据该收敛了但没有"）用积压数表达更直接——这也是这两条规则的做法。

## 3. 验收

1. `promtool test rules`：pending 涨到 1 但只持续 14 分钟不响、15 分钟响；inflight 同理；
   两条在 0 时都不响（反误报）。
2. `scripts/verify-backlog-metrics.py` 扩四项：
   - 插一条 `PENDING`（`next_retry_time` 放到远期，中继捞不走）→ `pending` 指标变 1；
   - 把它标成 `SENT` → 指标回 0；
   - 造一笔 `REFUNDING` + 一笔 `REQUIRED` → `inflight == 2`，且 `unsettled == 0`
     （证明两个指标不重叠，否则"补上 inflight"只是把同一个数算了两遍）；
   - 清理后两个指标都回落。
3. 负向：把 `inflight` 的统计条件改成 `UNKNOWN + FAILED`（照抄错的），第三项必红。
