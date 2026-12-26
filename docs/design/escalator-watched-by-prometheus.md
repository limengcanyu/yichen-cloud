# 升级进程自己挂了，谁去喊人（第一百四十九轮）

## 现象：链条的最后一跳没人看

135~148 让 `alert-escalate.py` 成了"没人管就再喊一声"的那个角色：按时间升级、
两级阶梯、记账跨重启。可它自己一死，`Prometheus → AM → escalate → 群` 就断在最后一跳：
告警还在 active，群里安静得像什么都没发生。

`E1`（`verify-alert-escalation.py` 第 9 项）只验了规则 `YichenAlertEscalatorDown`
**在**、且带 `bot="true"`——那是静态的"它应该响"。规则写了不等于测过（131 的教训），
这一轮验它**真响**。

## 这一轮踩的三个坑（都是"判据不干净"）

### 坑 1：这个 target 平时没人跑，规则此刻已经在响

`9103` 只有验证脚本临时起进程，其余时间是空的。所以 `up{job="alert-escalate"}` 长期是 0，
`YichenAlertEscalatorDown` **一直 firing**。本机开工时实测：`up=0`、`ALERTS` 1 条、
AM 里 1 条 active。

不先把这条旧账消掉，"杀了之后规则响了"什么都证明不了——它本来就是响的。

所以补 **A2**：起进程 → 等 `up=1` → 等 for 的 60 秒过去 → 规则自己 resolved、
AM 里也空。这一步过了，后面的"响"才是这次 kill 造成的。

### 坑 2：`ALERTS{alertname="X"}` 在 pending 时也有一条

第一版 B2 写成 `prom_one('ALERTS{alertname="X"}')`，kill 后 10 秒就拿到 1.0，判定"响了"。
实测对表才发现：

| t+ | `up` | `ALERTS{alertname}` | `ALERTS{alertname,alertstate="firing"}` | AM |
| --- | --- | --- | --- | --- |
| 10s | 0 | 1 | 0（pending） | 0 |
| 60s | 0 | 1 | 1 | 0 |
| **70s** | 0 | 1 | 1 | **1（active）** |

pending 是"表达式满足了、for 还没满"，离"有人收到消息"还有一整段。判据必须带
`alertstate="firing"`，等待窗口也要按 70 秒给，不是 45 秒。

### 坑 3：A2 的 resolved 通知会排队，基线不能马上取

适配器 `send_resolved: true`，A2 里那条旧告警恢复时会发一条"恢复"消息，文案里同样带
`没人升级了`。而且这条通知会在 AM 的 `group_interval` 里排一会儿队，A2 判完"AM 空了"
之后才到群里。

第一版 B1 在 A2 之后立刻取基线，结果 B1 数到群里多 2 条 → 判红，红的是"恢复消息来得晚"，
不是"规则响了"。

修法：取基线前先等群里**静默 30 秒**（连续两次计数相同），再数增量。

## 设计（六项）

| 项 | 做什么 | 判据 |
| --- | --- | --- |
| A0 | 起 escalate | `/metrics` 读得出、`polls_total >= 1`（不是刚起的空壳） |
| A1 | Prometheus 抓到了 | `up{job="alert-escalate"} == 1` |
| A2 | 旧账先消掉 | `firing` 消失 **且** AM 里空（130 秒） |
| B1 | 反证：不杀就不响 | 等 75 秒，`firing` 空、AM 空、群里增量 0 |
| B2 | 杀掉它 | `up=0` → `firing` → AM 1 条 → 群里增量 ≥1（带「没人升级了」） |
| C1 | 拉回来 | `up=1` 且 `firing` 消失（110 秒） |

`--blind-kill` 是反证开关：B2 不杀，看它会不会红。

**只 kill 自己 `Popen` 出来的那个 pid**（137 的规矩）：脚本绝不 pkill、绝不按端口杀
别人的进程。`require_free(9103)` 撞到占用就直接红并打出"自己看清楚是谁占的"。

## 实测

| 场景 | 结果 |
| --- | --- |
| 主路 | **6/6**：`up` 变 0 → ALERTS firing → AM 1 条 → 群里真收到 2 条 |
| `--blind-kill` | **5/6，只 B2 红** |

B1 与 `--blind-kill` 是两层反证：B1 证明"人活着就不响"（否则规则响的是"人在跑"，
不是"人不在"），`--blind-kill` 证明"没杀就一定收不到"（否则 B2 可能是别的什么让它响的）。

## 边界

- **整机断电 / Docker 整个没了**：Prometheus 自己也不在，没人喊。这是 133 就认下的边界。
- **AM 挂了**：规则照响，但没人转发。这是 136（`up` 覆盖审计）那条线的范围。
- **`--after 3600`**：脚本故意把升级阈值拉得极大——`YichenAlertEscalatorDown` 不该被
  升级进程自己去升级，那是"给自己的死讯转发"，绕成环。这一轮只验"它死了有没有人喊"。
