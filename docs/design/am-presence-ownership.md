# AM 里在不在：判据要先分清"这条是谁的"

139 给心跳立了 `probe` 标签。这一轮把它变成通用约定，并用到所有"AM 里有没有某条告警"的判据上。

## 现象

有三处判据直接问 AM"某条告警在不在"，查询只按 `alertname` 过滤，不分来源：

| 脚本 | 判据 | 期望 | 被同名探针污染时 |
| --- | --- | --- | --- |
| `verify-alert-deadman.py` B3 | AM 里**查不到** `YichenAlertPipelineDead` | 它绕过了 AM | **假红**：别人的同名探针让它看起来"走了 AM" |
| `verify-alert-watchdog.py` D3 | 暂停期间 AM 里**没有** `YichenPrometheusSelfDown` | 自抓自评救不了自己 | **假红** |
| `verify-alert-guard-liveness.py` B3 | AM 里**查得到** `YichenWatchdogGuardDown` | 它走正常通道 | **假绿**：别人的同名探针替它把这一项撑绿了 |

假绿比假红危险：假红是"多查一圈"，假绿是"这一项从此永远过"。

这不是假想。135 的升级探针就是用真名 `YichenServiceDown`、`instance=escalation-probe-f1-…` 灌进 AM 的；
138 的心跳就是这么被它污染的（当时修的是心跳侧的认领）。AM 里现在仍可能有历史探针残留。

## 约定

**任何验证脚本往 AM 灌的探针，labels 必须带 `probe="<脚本名>"`。**

这条约定已经在半场执行：`verify-alert-grouping.py`（`probe=<用例名>`）、
`verify-alert-grouping-resolved.py`（`probe=neg-<时间戳>`）、`verify-alert-delivery-retry.py`
（`PROBE_LABEL = "probe"`）都在用。缺的是：契约没写下来、没在"在不在"判据里用、135 的探针没打标。

## 判据

每个脚本内加两个纯函数（保持"零依赖、各脚本自带"的既有风格）：

| 函数 | 返回 | 用在哪 |
| --- | --- | --- |
| `owned(alerts)` | 不带 `probe` 标签的记录 | 不存在性判据（B3 / D3）与存在性判据（B3）都只看这个 |
| `probes(alerts)` | 带 `probe` 标签的记录 | 只用于在 detail 里报告"另有 N 条探针被排除" |

判据的 detail 必须打出被排除的条数——**沉默的过滤等于没有过滤**：如果哪天探针没打标，
detail 里看不出"我排除了 0 条"，人会以为过滤在工作。

## 反证

| 编号 | 脚本 | 动作 | 期望 |
| --- | --- | --- | --- |
| A | deadman | `--inject-presence`（灌一条**带** `probe` 的同名 `YichenAlertPipelineDead`） | B3 **仍绿**，detail 出现"排除 1 条探针" |
| B | deadman | `--inject-presence --blind-probe`（灌一条**不带** `probe` 的同名告警） | B3 **必须红**——这就是约定之前的老行为 |
| C | watchdog | `--inject-presence`（灌一条带 `probe` 的 `YichenPrometheusSelfDown`） | D3 **仍绿**，detail 显示排除 1 条 |
| D | guard-liveness | `--inject-presence`（灌一条带 `probe` 的 `YichenWatchdogGuardDown`） | B3 仍绿，且排除计数可见 |

A 和 B 成对才能说明问题：A 绿证明"带标的探针被排掉了"，B 红证明"不带标的探针真的会骗过判据"——
也就是这条约定不是可选的美化，是判据正确性的前提。

## 边界

- **不带 `probe` 标签的同名告警无法区分。** 判据能做的只有"按约定排掉带标的"；要给更硬的保证，
  得让 AM 侧按 `receiver` 或 `generatorURL` 认来源，那是下一层的事。
- **resolved 记录也会被数到。** AM 在 `resolve_timeout` 内保留 resolved 告警，`/api/v2/alerts`
  照旧返回。本轮的判据沿用现状（数"有没有"，不分状态），这一点与 132 一致。
- **只改三处判据 + 一处探针打标**（135 的 `am_fire`）。其余 30 多处 AM 查询不动——它们查的是
  "自己刚灌的那条在不在"，本来就带唯一 instance 或 probe 标签。
