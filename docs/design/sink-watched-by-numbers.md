# 账本自己哑了，谁去喊人（第一百五十轮）

## 现象：告警原文的账本不在任何人的账上

`scripts/alert-sink.py`（`:9099`）是 catch-all 路由 `local-sink` 的落点——AM 收到的每一条
告警（不管有没有进群、有没有被升级）都会在这里落一行 `/tmp/yichen-alerts.jsonl`。
它是事后追溯的唯一出处：群里消息会被刷掉，账本不会。

可它不在任何人的账上，三处证据：

| 证据 | 现状 |
| --- | --- |
| `deploy/prometheus/prometheus.yml` | 5 个 job：`yichen-services` / `prometheus` / `watchdog-guard` / `alert-forward` / `alert-escalate`，**没有 9099** |
| `deploy/prometheus/rules.yml` | 有 `YichenAlertForwardDown`、`YichenAlertEscalatorDown`……**没有一条看 sink** |
| `scripts/verify-chain-coverage.py` | `EXPECT_JOBS = 5` 且 A2 通过——审计脚本自己也没把它算进去 |

所以 sink 一死，群里照常有消息（群走 `:9100`，与它无关），没有一个人会发现
"从某一刻起告警原文一条没记"。审计层哑掉是安静的那种坏。

## `up == 0` 不够：它在，但活没干

这是本轮真正要挖的一层。sink 启动时只试写一次盘：

```python
try:
    with open(ARGS.out, "a", encoding="utf-8"):
        pass
except OSError as exc:
    say(...); return 2
```

试过之后就假设路径一直可写。实际会变：`/tmp` 被清理、磁盘写满、目录权限被改、
挂载点掉线。此后 `append_record` 抛异常，POST 回 500，AM 重试几次后丢弃——进程还在、
端口还在回 200、`up` 一直是 1，账本却从某一刻起是空的。

所以判据不能是"进程在不在"，得是"它还在不在真记账"。

## 判据：把"静默"和"记不下"分开

直接看"最后一条记录太旧"是错的：没有告警的夜里账本本来就该是空的，那样会天天误报。
必须区分两件事——**收到请求**与**记下一行**：

```
increase(yichen_alert_sink_requests_total[10m]) > 0
  and increase(yichen_alert_sink_records_total[10m]) == 0
```

收到过 POST 却一行没落 → 写着写不进去了。这条判据在静默期天然为假（no data），
不会因为"今天没告警"而喊。

sink 因此要暴露四个数（`/metrics`，Prometheus 文本格式；其它路径仍回原来的 JSON，
`verify-alert-rules.sh` 等老脚本不受影响）：

| 指标 | 含义 |
| --- | --- |
| `yichen_alert_sink_requests_total` | 收到的 POST 次数 |
| `yichen_alert_sink_records_total` | 成功落盘的告警条数（一行一条） |
| `yichen_alert_sink_write_errors_total` | 写盘失败次数（失败要计数，不能只吞异常） |
| `yichen_alert_sink_file_bytes` | 当前文件大小（顺带看轮转有没有真的发生） |

写失败时语义也要改对：POST 返回 **500**（没存下来就是没存下来），而不是现在的 200——
200 会让 AM 认为投递成功，重试都不做，账本缺口连痕迹都没有。

## 两条规则

| 规则 | 表达式 | for | 标签 |
| --- | --- | --- | --- |
| `YichenAlertSinkDown` | `up{job="alert-sink"} == 0` | 1m | `bot="true"` |
| `YichenAlertSinkStale` | `increase(requests[10m]) > 0 and increase(records[10m]) == 0` | 2m | `bot="true"` |

两条都带 `bot="true"`，走 `group-bot` 进群——这一跳（sink → 群）不经过 sink 自己，
所以 AM 活着就能送出去。

## 验证（八项，`scripts/verify-alert-sink-liveness.py`）

| 项 | 做什么 | 判据 |
| --- | --- | --- |
| A0 | 起 sink，灌一条 POST | `records_total` 增量 ≥1、账本真有行、`/metrics` 读得出四个数 |
| A1 | Prometheus 抓到了 | `up{job="alert-sink"} == 1` |
| A1.5 | **先证明 Prometheus 自己写得进盘** | `/api/v1/rules` 里所有 `lastError` 为空 |
| A2 | 旧账先消掉 | `YichenAlertSinkDown` 自己 resolved 且 AM 空（130 秒） |
| B1 | **反证：活着、正常收发时不响** | 150 秒里两条规则都不响、群里 0 条（静默期的反例见 promtool 用例 37） |
| B2 | 真停 sink | `up=0` → for 1m → `firing` → AM 1 条 → 群里有增量 |
| C1 | 起回来 | `up=1` 且 `firing` 消失 |
| D1 | **能收不能写** | 文件 400 + 目录 500 → 灌 3 条全 500、Δrequests≥3 而 Δrecords=0、ΔwriteErrors≥3；权限还回去后又记账 |

D1 是本轮的核心：它是唯一能证明"进程活着、端口通、账本却是空的"这件事有信号的一项。
`--blind-write` 反证：跳过只读改造，D1 必须红。

## 实测踩的五个坑（都是"判据看得见假象"）

### 坑 1：Prometheus 自己写不进 WAL，整套判据静默变空

第一次跑主路，B2 判红：`up=0`、AM 里有 1 条、群里真收到 2 条，唯独
`ALERTS{alertname="YichenAlertSinkDown", alertstate="firing"}` 查不到。

查 `/api/v1/rules` 才发现所有规则都是：

```
health=err   lastError='write to WAL: log samples: write /prometheus/wal/00000128: no space left on device'
```

本机 Docker 虚拟盘满了（`/dev/vda1 58.4G 100%`，宿主 Mac 还有 529G 空闲——满的是 Docker 的盘）。
规则**照常 firing**（`state=firing` 在 `/api/v1/rules` 里明明白白），但 `ALERTS` 这条序列
写不进 WAL，于是 `ALERTS{...}` 变成空集。

后果：所有"等到 firing 才判过"的判据都会把 firing 读成"没响"，而 A2 那种
`not firing(...)` 反向写法**恒真**——脚本会用最大的绿字告诉你"一切正常"。

修法不是改判据，是加 **A1.5**：先验所有规则 `lastError` 为空，否则直接红并说明
"这不算被测组件的问题"。环境修法：`docker builder prune -f` 腾出 11.1G，重启 Prometheus。

### 坑 2：AM 的排队通知会污染"新进程计数从零"

D1 里先起一个全新 sink，然后断言"计数必须是零"。实测读到 `requests=1 records=1`。

原因：C1 把 sink 拉回来时，AM 正在重发 `YichenAlertSinkDown` 的 resolved 通知
（`send_resolved: true`），新 sink 一开张就收到一条——它是**真的消息**，不是脏数据。
断言"零"等于要求"世界里没有别的告警"，不成立。

改成取基线比增量（`Δrequests` / `Δrecords` / `ΔwriteErrors`）。

### 坑 3：`YichenAlertSinkStale` 端到端等不到，规则层交给 promtool

这条规则判的是 10 分钟窗口：`increase(requests[10m]) > 0 and increase(records[10m]) == 0`。
而 A0/B1 已经灌过成功记录，counter 的 reset 会被 `increase` 并入窗口——D1 之后要等
窗口自然到期（10 分钟）才可能成立，CI 上不划算。

所以分层：**D1 验指标账**（收与记两个数的关系），**规则账由 promtool 第 35 组用例验**
（请求涨/记录不动 → firing；静默期两边都不涨 → 不响；正常期两边一起涨 → 不响）。

### 坑 4：只改目录权限不够

sink 启动时 `open(ARGS.out, "a")` 已经把文件建出来了；之后把目录改 500 只是不让人
新建/删除，往**已存在的文件**里写照样成功（文件还是 644）。必须同时把文件改成 400。

### 坑 5：`terminate()` 不等于端口腾出来了

D1 换实例时只 `terminate()` + `wait(5)`，超时异常被 `except` 吞掉，旧 sink 还占着 9099，
新起的那个 bind 失败立刻退出——`/metrics` 读到的是**旧进程**的计数。改成
`stop_sink()`：terminate → wait → kill → 轮询端口直到真空出来，拿不到就红。

## 与前一轮（149）的关系

149 证明了"escalate 死了，Prometheus 会喊"——那条路要经过 AM。这一轮补的是
**审计层**：sink 死了群里不会静默，所以它没有"用户能感觉到的症状"，只能靠账本自己说话。
两层不重叠：一条管"消息有没有人看"，一条管"记录有没有留下"。

## 边界

- sink 挂了**不影响**告警送达，所以不能指望"群里没人说话"来发现它——必须专门看。
- `YichenAlertSinkDown` 依赖 Prometheus 抓宿主机 `host.docker.internal:9099`；整机断电时
  一起没了，那种情况只能靠外部心跳（132 的 guard），本条不管。
- `EXPECT_JOBS` 从 5 改成 6：新增 job 不给 up 规则，`verify-chain-coverage.py` 的 A2 立刻红。
  这是故意的——审计脚本必须跟着账本一起长，否则它会继续"全绿"地漏掉新的一跳。

## 补遗：写失败的第一分钟（CI 首跑红之后补的）

CI 首跑在第 25 步「指标覆盖审计」就红了，没走到这一步：

```
✗ D 规则引用了不存在的指标名：yichen_alert_sink_records_total, yichen_alert_sink_requests_total
```

`verify-metric-coverage.py` 只看 Java 源码里的指标声明；脚本现写 `/metrics` 的必须登记在
`metric-coverage.yml` 的 `declared_extra`，否则静态扫描看不见，规则一引用就被判成"编造的指标"。
这条红很值得：它证明审计确实会拦下"新指标没人认领"，而不是一句摆设。

修的时候顺手补了一层判据——`Stale` 有个空档：

| 形态 | `Stale`（10 分钟窗口 + for 2 分钟） | `WriteFailing`（`increase[10m] > 0`、for 1 分钟） |
| --- | --- | --- |
| 写全失败、一直失败 | 会响（但慢 12 分钟） | 第一次失败后约 1 分钟响 |
| 写坏了、偶尔又写成功 | **不响**（记录在涨） | 响 |
| 进程不在 | 不响（`Down` 管） | 不响 |

所以补了 `YichenAlertSinkWriteFailing`：写失败本身就是信号，不必等"一条都没记下"。
`file_bytes` 不设规则——它只是排查时看账本多大，空账本由 `Stale` 抓、写失败由这条抓。

D1 因此多了一层：写失败造出来之后，顺带等 `firing` → AM → 群。这也是这一项第一次
**规则账端到端**，不再只验指标账：

| t+（约） | 现象 |
| --- | --- |
| 立刻 | `write_errors_total` 从 0 涨到 3，`Δrecords=0` |
| 15~30s | 规则进 pending |
| 90s 内 | `firing` → AM 1 条 → 群里 2 条（飞书 + 钉钉各一条） |

**恢复不给端到端**：`increase[10m]` 要等窗口滚过去才回 0，端到端等 10 分钟不值当。
这一半交 promtool 第 37 组：写坏过、之后不再涨 → 2 分钟时在响、15 分钟时窗口滚过不再响。

### 一个标签坑

`increase()` 不聚合，`job` / `instance` / `env` 会原样带上来；`Stale` 用 `sum()` 聚合掉了，
照它的 `exp_labels` 抄会漏三个标签，promtool 直接判 E1 失败。用例里三个标签都写了。
