# 被豁免的那一跳，有没有证据

## 现象：AM 是唯一一个"有人解释、没人验过"的环节

`chain-coverage.yml` 里 `alertmanager` 一直挂在 `unscraped` 下面：

> AM 自己挂了没有 up 规则可写：规则由 Prometheus 评估，而 Prometheus 通过 webhook
> 把告警推给 AM——AM 不在时 Prometheus 只会在自己的日志里打投递失败。这一层由 132 的
> guard 覆盖（它绕开 AM 直接推群），不重复设规则。

这段话是对的，但它是一句**论证**，不是一条**证据**。132 的 `verify-alert-guard-liveness.py`
验了两件事：guard 自己被杀会被规则喊（B1~B4），以及 **pause Prometheus** 时它会判 alarm
（D3，走的是"校准源过期、判据失去判别力"那条分支）。**AM 被 pause 从来没测过**。

两条分支完全不同：pause Prometheus 时判据是"我不知道两机差多少"；pause AM 时
Prometheus 活着、校准也活着，只是心跳不再进 guard，判据靠 `gap > 120` 往前推。
一个是"失明"，一个是"断线"——131 的教训正是：规则写了不等于测过。

## 本机实证（`/tmp/exp151.log`）

`docker pause yichen-cloud-alertmanager-1`，进程还在、端口还在、就是不答话：

| t+（相对 pause） | guard state | gap | 群里 |
| --- | --- | --- | --- |
| 0 | ok | 45.3 | 4 条（历史） |
| 20 秒 | ok | 65.3 | 4 |
| 60 秒 | ok | 105.4 | 4 |
| **80 秒** | **alarm** | 125.4 | **5**（+1 条「告警链路心跳断了——这条不经过 Alertmanager」） |
| 200 秒 | alarm | 245.7 | 5（不刷屏） |
| unpause+60 秒 | ok | 80.9 | 8（+恢复，以及 AM 把暂停期间积压的补发出来） |

盲窗 = 阈值 120 秒 − pause 那一刻心跳已有的滞后（本机 36~64 秒，随抓取节奏浮动），
实测落在 **51~84 秒**。也就是说：AM 挂掉之后一分钟左右，群里一定会有一声，且这一声
**不经过 AM**（guard 直接 POST 到 `:9100`）。

`unscraped` 里那条理由因此成立——但它现在有实测数字了，不再是"我们认为"。

## 落地：豁免要从"能讲通"升级成"有账可查"

### 1. `chain-coverage.yml` 的 `unscraped` 条目增加 `evidence:`

```yaml
- process: alertmanager
  port: 9093
  reason: >-
    ...
  evidence: scripts/verify-am-blind.py#B1 pause 后 51~84 秒群里出现一声（实测）
```

`verify-chain-coverage.py` 增加 **B3**：每条 `unscraped` 都必须带 `evidence`，且

- 脚本文件存在
- 脚本内容里真的出现那个项名（`#B1` 后面的部分）
- 证据里带数字（秒数）——"测过"要能报出量

写不出证据的豁免直接红：**豁免不是免检，是把检查挪到别处并留下凭据。**

### 2. 新脚本 `scripts/verify-am-blind.py`（六项，约 7 分钟）

| 项 | 做什么 | 判据 |
| --- | --- | --- |
| A0 | 前置 | guard 已收到心跳（`state=ok`、`gap` 有值），不是刚起来的空壳 |
| A1 | 反证 | 不 pause，等 75 秒，群里 0 条「心跳断了」 |
| B1 | 真 pause | 150 秒内群里出现一声「告警链路心跳断了」，并报出盲窗秒数 |
| B2 | 不刷屏 | 再等 45 秒，这条文案不增（alarm 期间只喊一声） |
| C1 | unpause | AM 重新答话，群里出现「心跳恢复」 |
| D1 | 断链期间没丢 | 暂停期间 `prometheus_notifications_errors_total` 在涨，恢复后 `sent_total` 接着涨 |

D1 为什么不用"灌一条探针告警看它恢复后是否补发"（最初就是这么写的，实跑红了）：
探针会被三件事同时干扰——适配器的 300 秒去重窗口、AM 的 `resolve_timeout: 1m`
（暂停超过 1 分钟，恢复时它已经被判过期）、以及 `group_interval` 的批次合并。
判据红在哪个原因上都说不清。换成 Prometheus 自己的两本账就干净了：
**它在 AM 不答话时记失败并重试，恢复后成功计数继续涨**，这两条曲线就是"积压没丢"的
机制证据，与去重、过期、合并全都无关。

### 3. 反证：`--blind-hold`

不 pause，直接看结果——B1/B2/D1 必须红（没制造断链，就什么都证明不了），
A0/A1 仍然绿（它们说的是"AM 活着时不喊"）。这一层的意义和 147 的 `--blind-level2`
一样：门禁本身要先证明它会在该红的时候红。

## 边界（写清楚，不假装覆盖）

- **整机断电**：guard 与 AM 同机，一起没了。这一层由 131 的 deadman（外部探针）覆盖。
- **AM 挂超过 `resolve_timeout`**：恢复时暂停期间那些告警可能已被判过期。Prometheus
  会重发（它那边还没恢复），所以群里看到的是"迟到的一批"，不是"丢掉的一批"——D1
  的 `errors` 增长就是这件事的证据。
- **`--max-gap` 的取舍**：调到 60 秒能缩短盲窗，但实测正常状态心跳内容滞后就有
  47~72 秒（132 的记录），会天天误报。120 秒是"宁可晚 1 分钟，不要天天喊狼来了"。
