# 链路上还有哪一跳没人看

## 这一层在问什么

135 之后，链条是：

```
服务 ──up──► Prometheus ──规则──► Alertmanager ──webhook──► 适配器 ──► 飞书/钉钉
                │                     │                       │
            自抓自己            死信守护 guard              按渠道记账
```

每一轮都在补一环：130 补"服务挂了没声"，132 补"监控瞎了谁来喊"，
133 补"guard 挂了谁来喊"，134 补"消息没进群"，135 补"进群了没人管"。

但这一串修完，有一个问题从来没被问过：**这条链上一共有几个进程，每个都有谁在看？**
不是"我感觉都覆盖了"，是逐个数出来对一遍。数出来就发现了一个洞。

## 数一遍

`deploy/prometheus/prometheus.yml` 里有 5 个 job，也就是 5 个被抓的对象：

| job | 谁在看 | 缺口 |
| --- | --- | --- |
| `yichen-services`（7 个服务） | `YichenServiceDown`（`up == 0`） | — |
| `prometheus`（自抓） | `YichenPrometheusSelfDown`（`up == 0`） | 自己死后规则也没了，靠 guard 兜 |
| `watchdog-guard` | `YichenWatchdogGuardDown`（`up == 0`） | — |
| `alert-forward`（适配器） | `YichenAlertChannelDead` | **这个不算**，见下 |
| `alert-escalate`（升级） | `YichenAlertEscalatorDown`（`up == 0`） | — |

`YichenAlertChannelDead` 看着像是看住了适配器，其实看的是**渠道**，不是进程。

## 为什么 134 的规则救不了"进程没了"

它的判据是 `now_seconds - last_success_seconds > 900`：适配器的时钟在走、
最后一次成功的时刻停在原地，差出一刻钟就是渠道哑了。

这个判据成立的前提是**进程还活着**——两个数字里至少有一个在动。进程整个死掉时，
Prometheus 抓不到 `/metrics`，两条时间序列**一起冻在死前那一刻**，差值恒等于死那一瞬
的差值（通常是 0 或几秒）。规则拿到的是一个永远不超过 900 的数，于是永远不响。

promtool 已经证过这件事（喂 `now=1000x10`、`last=1000x10`，`YichenAlertChannelDead`
的 `exp_alerts: []` 通过）。5 分钟之后序列过期，规则连样本都没有，更不会响。

**这两种坏法要两套判据**：

| 坏法 | 进程 | 该看什么 | 现有规则 |
| --- | --- | --- | --- |
| 渠道哑了（机器人被踢、token 过期、群解散） | 活着 | 两个时钟的差 | `YichenAlertChannelDead` ✅ |
| 进程没了（崩了、被 kill、OOM、部署失败） | 死了 | `up{job="alert-forward"} == 0` | **没有** ❌ |

## 补的那条规则不能带 bot

这是这一轮第二个要认下来的东西。适配器死了，`alertmanager.yml` 里指向它的两个
receiver 一起死：

- `group-bot` → `:9100/alert`
- `group-bot-secondary` → `:9100/alert?channel=dingtalk`

两个 URL 的主机端口是同一个进程。所以 134 那条"换渠道喊"在**进程死**这个场景里
不再是换渠道，还是打同一台已经关机的机器。这跟 132 拒绝"让 AM 报告 AM 挂了"是
同一个错误：**用坏掉的东西报告它自己坏了**。

所以 `YichenAlertForwardDown` 刻意**不带 `bot` 标签**，让它落到父 route 的
catch-all → `local-sink`（`:9099`，`scripts/alert-sink.py`，一个独立进程），落盘。
`local-sink` 是这条链上唯一一个"不经过适配器也能留下痕迹"的出口。

## 认下的边界

- **`alert-sink.py` 自己死了没人知道**。它是最后的落盘口，也没有被 Prometheus 抓。
  再往下加就是"观察者的观察者的观察者"，总有一层要靠人。这一轮的止点是：
  每个**被抓的** target 都有 up 规则；没被抓的进程必须在这里写明理由。
- **`up` 只说明"抓得到"**，不说明进程在干正事。适配器可能活着但每轮都 502——
  那是 134 的账。两者互补，不重复。
- **Prometheus 重启后的头 15 秒**，`up` 是 `unknown` 而不是 0，规则不会有样本。
  这 15 秒的空窗不再加规则，认下。

## 六项验证

`scripts/verify-chain-coverage.py`：

| 项 | 断言 |
| --- | --- |
| A1 | 从 `prometheus.yml` 解析出 5 个 job，一个不少 |
| A2 | 从 `rules.yml` 解析出所有 `up{job="X"} == 0`，覆盖到 4 个 job |
| B1 | `alert-forward` 有 up 规则（本轮补上的那条），且**不带 `bot`** |
| B2 | 缺口清单一对一：被 up 规则覆盖的 job ∪ 白名单 = 全部 job，不多不少 |
| C1 | 规则里引用的 job 都真实存在于 `prometheus.yml`（改名即红） |
| D1 | **行为验证**：真起适配器 → `up=1`；kill 掉 → `up=0` → 1 分钟后 `local-sink` 收到 `YichenAlertForwardDown`；再起 → 收到解除 |

D1 是这一轮唯一"能证明它真的会喊"的部分，其余是静态账。它要真停一个进程，
所以脚本自己拉起适配器与 sink，跑完自己清掉。

## 反向证明（都真跑过红）

静态三条，用 `--static-only` 几秒出结果：

| 改动 | 结果 |
| --- | --- |
| 删掉 `YichenAlertForwardDown` | A2 覆盖只剩 4 个、B1 红、B2 报"alert-forward 没有说法"（2/5） |
| 给它带上 `bot: "true"` | B1 红："那个 receiver 指向的就是 :9100 自己，发不出去"（4/5） |
| 把 `job="alert-forward"` 拼成 `alert-foward` | C1 红（指向空气）、B2 红（白名单里出现不存在的 job）（2/5） |

行为那条（D1）的红是这一轮唯一不能靠改文件造出来的：真 kill 一次进程，等它被念成
`up=0`，再等 1 分钟 `for` 过去。它红过一次，原因值得记下来——见下。

## 两个坑

- **改完 `rules.yml` 忘了让 Prometheus 重载**。D1 第一次跑红，日志里一句
  `up=0`、一句"没收到"，看着像规则写错了，其实是 Prometheus 里还挂着 24 条旧规则。
  本机没开 `--web.enable-lifecycle`，要 `docker exec yichen-cloud-prometheus-1 kill -HUP 1`。
  脚本因此加了一道预检：先查 `/api/v1/rules` 里有没有这条规则，没有就几秒内红并直接
  提示要 HUP，而不是干等 240 秒。
- **Prometheus 刚重启时 `up` 是 `unknown` 不是 0**。这时规则没有样本，不响——这 15 秒
  的空窗前面已经认过，不要在验证里把它当成"规则坏了"。
