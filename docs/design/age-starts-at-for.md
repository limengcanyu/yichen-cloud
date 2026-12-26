# 起算点是"故障开始"，不是"for 满足"（第一百四十六轮）

## 现象：`startsAt` 不是故障发生的时刻

145 把 `age = now - startsAt` 的钟差校准了。这一轮量的是同一个减法里的**另一个词**：
`startsAt` 到底是什么时刻。

Prometheus 的 `/api/v1/alerts` 给了 `activeAt`（规则开始命中，含 pending），
AM 的 `/api/v2/alerts` 给了 `startsAt`。本机实测 11 条逐条对表：

| alertname | instance | 规则 `for` | `startsAt − activeAt` | 差 − for |
| --- | --- | --- | --- | --- |
| YichenAlertForwardDown | host.docker.internal:9100 | 60s | **60.00** | −0.00 |
| YichenServiceDown | order-service:8204 | 60s | **60.00** | −0.00 |
| YichenAlertEscalatorDown | host.docker.internal:9103 | 60s | **60.00** | −0.00 |
| YichenWatchdogGuardDown | host.docker.internal:9101 | 60s | **60.00** | −0.00 |
| YichenWatchdog（心跳） | —（无 instance） | 0s | **−0.00** | −0.00 |

差值不是抖动，是**精确等于规则的 `for` 时长**。也就是说：

```
startsAt = activeAt + for        # "for 满足了"，不是"故障开始了"
```

`for: 0` 的心跳两者相等，这一对是上表的对照组——它证明差值不是 AM 或时钟造成的，
而是 `for` 造成的。

## 为什么这是升级链路的病

`alert-escalate.py` 判"这条告警多久没人管了"，减的是 `startsAt`：

```
age = now - startsAt - skew
```

所以它算出来的每一秒，都**少了一整段 `for`**：

| 规则的 `for` | 一条告警真实已经发生 | 升级判据看到 | 偏差 |
| --- | --- | --- | --- |
| 1m（本仓现状） | 5 分钟 | 4 分钟 | 少 1 分钟 |
| 10m | 5 分钟 | **还没到 `for`，根本不发** | 少 10 分钟 |
| 30m | 40 分钟 | 10 分钟 | 少 30 分钟 |

偏差方向是"更晚才喊人"——145 刚论证过这个方向不能有（宁可早喊一声，不肯晚喊），
而且它的量级是钟差的**一千倍**：钟差是毫秒，`for` 是分钟。

## 判据：把 `for` 加回起算点

- 起一个后台线程读 Prometheus 的 `/api/v1/rules?type=alert`，按 `alertname` 建
  `name → duration(秒)` 的表，`--rules-interval`（默认 60 秒）刷新一次。
- `age = now - startsAt - skew + for_of(alertname)`。
- 查不到这条规则（规则刚删、或者规则不在 Prometheus 里）→ **按 0 加**，并计数
  `forUnknown`，在 `/status` 里能读到。不猜、不默认 60：默认值会让"查不到"变成一个假的加成。
- `--blind-for`：反证开关，不加 `for`（回到 146 之前的行为）。

### 为什么不干脆用 `activeAt`

因为 AM 不转发 `activeAt`：`/api/v2/alerts` 只有 `startsAt`/`endsAt`/`updatedAt`。
升级进程能拿到的只有 `startsAt`，所以只能"用规则表把它翻译回去"。
这条限制要写在这里，否则下一轮会有人问"为什么不直接用 activeAt"。

## 反证

判据要在**同一条载荷**上成对：

| 实例 | 起法 | 载荷 | 期望 |
| --- | --- | --- | --- |
| P | 默认（读规则表） | `startsAt` = 现在 − **10 秒**，alertname 的 `for: 60s` | **升级**（10 + 60 = 70 > 阈值 30） |
| Q | `--blind-for` | 同一份载荷 | **不升级**（10 < 30） |

P 是这一轮的新行为，Q 是 145 的行为。只测 P 会假绿（任何原因升级都算过），
所以两个都要有，且 Q 必须在同一份载荷上不升。

## 边界

- 只影响"多久没人管"这一处；`TRACKED["first"]` 仍记本机首次看见的时刻，不改。
- `for` 表是 Prometheus 的规则表，不是 AM 的；两者不一致时以 Prometheus 为准（`startsAt` 是它打的）。
- 规则名与告警名必须一致（我们的规则都用 `alert: <name>`，与 `r["name"]` 相同）。
- 不解决"`for` 之后再挂住"的情况：一条 `for: 10m` 的规则在 pending 期间告警还不存在，
  这 10 分钟里没有任何东西能喊人——那是 `for` 本身的取舍，不是升级链路的缺陷。
