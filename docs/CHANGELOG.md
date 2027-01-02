# 变更记录

## 2027-01-02（第一百七十三轮）：清账第九笔——自证窗口把「补投延迟」算成了负数

### 这一笔不用起业务栈

`verify-alert-delivery-retry.py`（接收端不在的那几十秒，告警去哪了）的探针是
`POST /api/v2/alerts` 直投的，不碰任何业务服务也不停容器——明账里唯一一个「只靠 AM 就能跑」
的。所以这一笔不用像 172 那样先起 compose。

接线点在 D 段：接收端起回来之后。

### 第一次跑就露出一件事：E 的延迟是 −1 秒

`ensure()` 要推一条哨兵再等它落盘（最长 5 秒）。第一版把 `started_at` 取在 `ensure()`
**之后**，于是「接收端起好」这个时刻被推到自证结束，而 AM 的补投已经在自证窗口里完成了：

```
[PASS] E 补投延迟在门槛内 — 接收端起好后 -1 秒收到（门槛 100 秒）
```

判据写的是 `-5 <= lag <= 100`，−1 恰好压在下限上——再慢一点（自证耗时超过 5 秒）就会红，
而那时真正发生的事是"补投很快"，不是"延迟异常"。

改法：`started_at` 取在 `start_sink()` 返回那一刻，`ensure()` 放到它后面。自证耗时于是
落在"已起好"这一侧，E 变成正数。

### 实测

| 跑法 | 结果 |
| --- | --- |
| 正跑（`started_at` 在 `ensure` 之后，第一版） | 7/7，但 **E = −1 秒**（压在下限边上） |
| 正跑（`started_at` 移到 `ensure` 之前） | 7/7：F 接收端不在期间 0 条、D 补投 1 条、D2 startsAt 差 1 秒、**E = 6 秒** |
| 反证 `SINK_GUARD_FORCE_FAIL=1` | rc=1，A/B/C/F 先跑完（4/4）后尺子红；9099 空闲、残留 `alert-sink.py` 0 个 |
| `verify-sink-selfcheck.py --strict` | 8/8，19 个起了 sink、**3 个在明账里、0 个不在** |

### 动到的文件

`scripts/verify-alert-delivery-retry.py`（`import sink_guard`、D 段 `started_at` 提前、
`ensure(SINK_PORT, out=str(out_path), proc=sink_proc)`）、`scripts/verify-sink-selfcheck.py`
（明账 4→3）、`docs/CHANGELOG.md`、`docs/TESTING.md`。

## 2027-01-02（第一百七十二轮）：清账第八笔——这一笔要求「服务真的在跑」

### 前七笔都能靠「只起接收端」跑，这一笔不行

`verify-alert-blind.py`（监控自己瞎了的时候，群里一个字都没有）的前提是
`up{instance="user-service:8201",job="yichen-services"} == 1`：它要 pause 真服务、让
`YichenServiceDown` 真响一次，再 pause Prometheus 110 秒，看 AM 里那条挂着的告警会不会
自己消失、群里会不会冒出「已恢复」。

本机业务容器已经 `Exited` 十天，所以这一笔一直挂在明账里。这轮先把**最小依赖集**起来：

```
cd deploy && docker compose up -d mysql nacos user-service
```

`depends_on` 把 redis 一并带起来；四个容器都被 compose 判成 `healthy`，30 秒后
`up{instance="user-service:8201"}=1`（其余六个服务仍是 0，AM 里对应六条 `YichenServiceDown`，
脚本按 instance 过滤，不受影响）。

### 接线

`start_sink()` 自带「端口能 `GET /`」的等待（15 秒），所以 `ensure()` 不会撞空窗；
哨兵按判据也进不去——`am_state()`、`sink_events()`、`prom_up()` 全都按
`instance == user-service:8201` 过滤，哨兵是 `YichenSinkGuard`；况且脚本在起完接收端
15 秒后会把落盘清空。

### 实测

| 跑法 | 结果 |
| --- | --- |
| `--yes` 正跑 | **7 项全过**：A1 真规则闭环（for 60s + 评估 15s）；B1 停 Prometheus 110s 后 AM 里仍 active；B2 这期间接收端只有 1 条 firing、resolved 0 条；C1 同一时刻 user-service 仍是暂停的；D1 `/-/ready` 超时而告警还挂着；D2 回来后仍是同一条、新增 0 条；E1 全程只 1 条（下线一条、恢复零条、重报零条） |
| 反证 `SINK_GUARD_FORCE_FAIL=1` | rc=1、一条「尺子自证失败」，9099 空闲、残留 `alert-sink.py` 0 个、`prometheus` 与 `user-service` 都**没有**被 pause（失败点在 A 段之前，`finally` 里也没有可撤的暂停） |

时间线（正跑）：16:56:26 报下线 → 停监控 110 秒群里无消息 → 监控回来仍是同一条。

### 环境收尾

起过的四个容器（mysql / nacos / redis / user-service）在收尾时停回去，恢复成本轮开始时的
`Exited` 状态；`prometheus` 与 `alertmanager` 保持原样。

### 动到的文件

`scripts/verify-alert-blind.py`（`import sink_guard`、`ensure(SINK_PORT, out=str(out), proc=sink)`）、
`scripts/verify-sink-selfcheck.py`（明账 5→4）、`docs/CHANGELOG.md`、`docs/TESTING.md`。

## 2027-01-02（第一百七十一轮）：清账第七笔——两把尺子本身就是地基

### 这一笔的接收端不是配角

`verify-alert-watchdog.py`（监控自己瞎了谁来按警铃）起两个接收端：

- `:9101` —— C1「心跳节拍 ≥3 条、间隔在 [8,60]」、C2「心跳新鲜」都是从它数出来的；
- `:9099` —— C3「群里不刷屏：心跳 0 条」也是从它数出来的。

也就是说这两个进程**本身就是后面每一项的尺子**。`:9099` 那个哑掉时，C3 读到 0 行会
漂亮地绿——正是 161 踩过的假绿形态；`:9101` 哑掉时，C1 会报成「心跳没来」，把一个
接收端故障说成链路故障。

接线点：两条 `ensure()` 各紧跟自己的 `start_sink()`（起一个、验一个）。判据不吃哨兵：
`heartbeats()` 只认领 `alertname=YichenWatchdog` 且不带 instance，哨兵叫
`YichenSinkGuard`；而且脚本在起完接收端 18 秒后会把两个落盘文件清空，哨兵连行都不会留下。

### 实测

| 跑法 | 结果 |
| --- | --- |
| `--yes` 正跑 | **12/12**：C1 三条间隔 [20.0, 20.0] 秒、C2 等到 32.7 秒新鲜条（钟差 +0.006 秒）、C3 群里心跳 **0** 条；D1 暂停 105 秒内仍收到 6 条、D2 注解时刻全停在同一点落后 193.6 秒、D3 AM 里 `YichenPrometheusSelfDown` 0 条；E1 恢复后 27.6 秒重新走起来 |
| 反证 `SINK_GUARD_FORCE_FAIL=1` | rc=1、一条「尺子自证失败」，9099 与 9101 都空闲、残留 `alert-sink.py` 进程 0 个 |
| 顺序实验（改成「两个接收端都起完再验」） | 反证同样不留孤儿——因为这个脚本自己有 `finally: stop_sinks()`，165 里那五个脚本没有，才留过 5 个孤儿 |

最后一行是这轮顺手量出来的差别：`proc=` 这个参数在**没有 finally 兜底**的脚本里是必需品，
在有兜底的脚本里是第二道保险。写进 TESTING 里，免得后面清账时把一个「已经不会漏」的地方
当成「必须改的地方」反复纠结。

### CI 实测（run `53251293851`，head `0b276e7`，success）

三 job 全 green：`格式 + 静态检查 + 单测` 0:56、`集成验证 A · 业务链路` 18:04、
`集成验证 B · 调度 · 告警 · 故障注入` 1:21:12，整 run 1:22:14。

本轮接线的那一步 `监控自己瞎了谁来喊（自抓自评是循环依赖 · 心跳得带会走的数字）` success；
紧邻的 `心跳断了谁去喊人（外人坐在 :9101 · 绕过 AM 直接推群）` 也 success——两条都走
同一对接收端，接线没有把它们的判据搅乱。

### 动到的文件

`scripts/verify-alert-watchdog.py`（`import sink_guard`、两条 `ensure(..., proc=...)` 各跟
自己的 `start_sink`）、`scripts/verify-sink-selfcheck.py`（明账 6→5）、
`docs/CHANGELOG.md`、`docs/TESTING.md`。

## 2027-01-02（第一百七十轮）：清账第六笔——它自己的 sink 起得比尺子慢

### 这一笔是本机第一次真跑

`verify-chain-coverage.py`（链路上还有哪一跳没人看）在明账里待了好几轮，一直是
「本机缺 Prometheus 就跳过、只靠 CI」。今天本机 `prometheus` 与 `alertmanager` 都在
（`/-/ready` 200，28 条规则已加载），于是有机会真跑一遍——也才有机会发现接线前的那个空窗。

接线点在 `start_sink()` 之后：`ensure(ARGS.sink_port, out=SINK_OUT, proc=sink_proc)`。
它的 D1 判据是 `alertname == YichenAlertForwardDown` 且 `startsAt` 晚于 kill 时刻，
哨兵（`YichenSinkGuard`）不会混进去，所以**不需要 `strip_guard`**。

### 第一次跑就红在尺子上：`9099 上问不到 sink`

```
尺子自证失败：9099 上问不到 sink（端口没起？看 sink 日志）
```

根因不在尺子：这个脚本的 `start_sink()` 只 `Popen`，从不等到端口可用；它后面靠
`wait_for(sink_alerts)` 慢慢轮询，所以历来不需要「起来」这件事被确认。而 `ensure()`
一进门就问 `GET /`，撞上空窗就判红。

修法照其它脚本的既有范式：`start_sink()` 里等到 `health(port)["pid"] == proc.pid`
（最多 10 秒），进程先退就直接把退出码和日志路径打出来。尺子现在不会再把「起晚了」
说成「哑了」。

### 第二次红在基线：AM 在那 180 秒里掉了

修完端口等待，D1 又红了一次，但这次红得对：

```
D1 适配器死了会被喊 — 基线不干净：180 秒内 AM 里 YichenAlertForwardDown 没清掉（或读不到 AM）
```

排查发现 `yichen-cloud-alertmanager-1` 在本轮中途 `Exited (255)`（`prometheus` 早前也是
同样的 255）。`am_has()` 把「读不到」返回 `None`、判据要的是严格的 `False`，所以不掉进
「读不到=没有」的假绿——这正是 136 那条注释想要的。把容器拉回来、AM 状态为空（alerts 不
持久化）后重跑，基线立刻干净。

### 实测

| 跑法 | 结果 |
| --- | --- |
| `--static-only` | 6/6（A1/A2/B1/B2/B3/C1） |
| 第一次完整跑 | 6/7，尺子红（`9099 上问不到 sink`）——`start_sink` 不等端口 |
| 补了端口等待后再跑 | 6/7，D1 红在「基线不干净」——AM 容器 `Exited (255)` |
| AM 拉回来后重跑 | **7/7**，D1 收到 `startsAt=2027-01-02T01:50:41.057Z` 的 `YichenAlertForwardDown`，跑完 9099 空闲 |
| 反证 `SINK_GUARD_FORCE_FAIL=1` | rc=1、一条「尺子自证失败」、9099/9100 都空闲、残留 `alert-sink.py` 进程 **0** 个 |
| `verify-sink-selfcheck.py --strict` | 8/8，19 个脚本起了 sink、**6 个在明账里、0 个不在** |

### CI 实测（run `53232268363`，head `801e4e2`，success）

三 job 全 green：`格式 + 静态检查 + 单测` 1:08、`集成验证 A · 业务链路` 17:43、
`集成验证 B · 调度 · 告警 · 故障注入` 1:21:26，整 run 1:22:59。

本轮接线的那一步 `链路上每一跳都要有人看（up 覆盖审计 · 真 kill 一次）` success——
它现在起完 sink 会先让尺子验一条，再往下等 kill 引发的那条；
第 60 步 `接收端到底记没记账（--strict + 明账断言）` 也 success，明账 6 之后
`个在明账里，0 个不在` 仍成立。

### 环境插曲（如实记）

本轮 `prometheus` 与 `alertmanager` 各 `Exited (255)` 一次，都靠 `docker start` 拉回；
两个容器在 `docker stats` 里分别顶到 314MiB/448MiB 与 52MiB/128MiB 的上限附近。
这不是脚本能修的东西，但它决定了「本机能不能跑完 D1」——所以基线不干净时脚本宁红，
也不拿「AM 读不到」当「没有」。

### 动到的文件

`scripts/verify-chain-coverage.py`（`import sink_guard`、`start_sink()` 等端口归自己、
`ensure(..., proc=proc)`）、`scripts/verify-sink-selfcheck.py`（明账 7→6）、
`docs/CHANGELOG.md`、`docs/TESTING.md`。

## 2027-01-01（第一百六十九轮）：清账第五笔——改配置的脚本，先带着尺子把接收端验一遍

### 这一笔多一个风险：它会动配置、也会抢端口

`verify-alertmanager-config-guard.py`（改坏了配置谁来拦）验的是 `/-/reload` 语义：
把 `alertmanager.yml` 原地写坏、reload 必须 400+、旧配置继续跑、还原后 reload 回 200。
它在动手之前会先起一个接收端 —— 而且**会把 9099 上现有的 sink 杀掉**（要独占端口）。
这些是既有行为，没动。

接线位置选在"端口确实归自己"之后（`reply["pid"] == proc.pid`），推一条哨兵再往下走。
它的 D 项「坏配置下仍能收告警」是按 `alertname` 找那条探针（`saw_alert`），哨兵的名字
是 `YichenSinkGuard`，不会混进判据；`ensure()` 等到哨兵真落盘才返回，本身就是
"这个接收端确实在记账"的证据。

### 实测

- 接线后正跑：**6/6 通过**（A 基线 / B 坏配置被拒 500 / C 旧配置还在跑 /
  D 坏配置下仍能收 / E 还原后 reload 200 / F 文件字节已还原）
- 跑完 `deploy/alertmanager/alertmanager.yml` 的 `git status` 是干净的（sha 回到 `49cb3d1f`）
- `verify-sink-selfcheck.py --strict`：8/8 通过，**19 个脚本起了 sink、7 个在明账里、0 个不在**
- 明账 8 → 7（去掉 `verify-alertmanager-config-guard.py`）

### CI 实测（run `53111694866`，head `d75fe4c`，success）

三 job 全 green：`格式 + 静态检查 + 单测` 0:50、`集成验证 A · 业务链路` 18:14、
`集成验证 B · 调度 · 告警 · 故障注入` 1:20:55，整 run 1:22:30。

关键两步：CI 里「改坏配置会不会把告警改哑（reload 被拒 · 旧配置还在跑 · 通道仍能收）」
success —— 这一步现在跑的就是接好线的配置守卫，多推的那条哨兵没有把它的判据搞乱；
第 60 步「接收端到底记没记账（`--strict` + 明账断言）」success —— 明账收到 7 之后，
`个在明账里，0 个不在` 这句仍然成立。

### 动到的文件

`scripts/verify-alertmanager-config-guard.py`（`import sink_guard`、`start_sink()` 在
pid 对上之后 `ensure(..., proc=proc)`）、`scripts/verify-sink-selfcheck.py`（明账 8→7）、
`docs/CHANGELOG.md`、`docs/TESTING.md`。

## 2027-01-01（第一百六十八轮）：清账第四笔——判据本来就有记号，哨兵自己会被挡在外面

### 这一笔不需要过滤，但要说清为什么

`verify-alert-storm.py`（一次故障风暴群里收几条）判的是「接收端落盘几次」：A2 要 30 次、
D2 要 1 次。看着和上上轮的轮转一样脆，其实不一样——它的落盘判据是
`sink_records(out, run)`：**只数 `labels.run == 本轮记号` 的行**。哨兵不带 `run`，
落进去也数不着。

所以这一笔接线只加 `ensure(..., proc=proc)`，不加 `strip_guard`、不加 `is_guard_line`。
这是清账的第三类：**判据自己带记号**。

### 证据（不是推断）

带 `--keep-logs` 跑完，直接数落盘文件（`/tmp/yichen-storm.jsonl`）：

| 数 | 值 |
| --- | --- |
| 文件总行数 | 64 |
| 其中 `alertname=YichenSinkGuard` 的行 | **1** |
| `run=storm-split-140912` 的行 | 30（A2 要 30） |
| `run=storm-merge-140912` 的行 | 30（这一组 30 条挤成 1 页） |

哨兵确实落进去了，而 A2/D2 的数一个没变——说明挡它的是判据里的 `run` 过滤，
不是事后剔除。

### 实测与明账

- 接线后正跑：**9/9 通过**（A1/A2/B1/C1/E1/D1/D2/D3/D4）
- `verify-sink-selfcheck.py --strict`：8/8 通过，**19 个脚本起了 sink、8 个在明账里、0 个不在**
- 明账 9 → 8（去掉 `verify-alert-storm.py`）

### 动到的文件

`scripts/verify-alert-storm.py`（`import sink_guard`、`start_sink()` 在 `wait_http` 之后
`ensure(..., proc=proc)`）、`scripts/verify-sink-selfcheck.py`（明账 9→8）、
`docs/design/unguarded-sink-ledger.md`（三类的实证：记号 / dict / 行 / 留白）、
`docs/CHANGELOG.md`、`docs/TESTING.md`。

## 2027-01-01（第一百六十七轮）：清账第三笔——账本自己哑了的脚本，接线还撞上「不能连跑」

### 接线第一步不是 ensure，是等它真的 listen

`verify-alert-sink-liveness.py`（账本自己哑了谁去喊人）清账时，第一版直接把
`ensure()` 塞在 `Popen` 后面，一跑就红：

```
尺子自证失败：9099 上问不到 sink（端口没起？看 /tmp/yichen-sink-liveness.log）
```

`Popen` 返回不代表端口已经 bind。改成先轮询 `GET /` 直到 `pid == proc.pid` 再推哨兵，
这一路才通。顺带证明 165 的收尾在"失败发生在 Popen 之后一瞬"时也管用——那次红完
9099 是空的，没有孤儿。

### 三处启动接线，一处留白

`start_sink(logfile, out=OUT, guard=True)`：A0（首次起）、C1（拉回来）都推哨兵，
**D1 给 `guard=False`**。D1 的前提是「新账本、计数从零起」，哨兵会打破它。

留白不是猜的——D1 也接上跑了一次：干净窗口下**照样 8/8**，但 `Δrequests` 从 3 变成 7。
当前判据用增量扣掉所以不红；哪天给 D1 加「窗口内零增长」这类判据就会红。所以这条
写清楚：**留白不是修 bug**。

### 撞上的真问题：这个脚本不能连跑

清账过程中连着跑了三次，第二次开始红，红的还不是 D1：

| 跑法 | B1（活着时三条规则都不响） | D1 | 说明 |
| --- | --- | --- | --- |
| 干净环境第一次 | PASS | PASS | 8/8，D1 闸门 Δrequests=3 |
| 紧接着第二次（隔 2 分钟） | **FAIL**：WriteFailing=True | **FAIL**：群里=0 | 上一轮 D1 造的 3 次写失败还在 `increase[10m]` 窗口里 |
| 隔 10 分钟再跑 | PASS | PASS | 8/8，Δrequests 回到 3 |

第二行有两个叠加原因：写失败进了 10 分钟 increase 窗口，B1 阶段 `YichenAlertSinkWriteFailing`
就已经 firing 并投递过；AM 的 `repeat_interval: 1h` 让 D1 阶段不再新投一次，于是
`BOT.hits` 增量为 0 → D1 判"没人知道"。**都是脚本自己的上一次留下的，不是被测组件的问题。**

所以跑这个脚本两次之间要空 10 分钟以上；CI 每次都是全新 runner，不受影响。

### 实测与明账

- 接线后（干净窗口）：8/8 通过，A0「账本 2 行、records_total 从 1 涨到 2」（哨兵 1 行 + 探针 1 行）
- `verify-sink-selfcheck.py --strict`：8/8 通过，**19 个脚本起了 sink、9 个在明账里、0 个不在**
- 明账 10 → 9（去掉 `verify-alert-sink-liveness.py`）

### 动到的文件

`scripts/verify-alert-sink-liveness.py`（`import sink_guard`、`start_sink(..., guard=True)`
+ 等 listen 再自证、D1 传 `guard=False` 并写清留白理由）、
`scripts/verify-sink-selfcheck.py`（明账 10→9）、`docs/design/unguarded-sink-ledger.md`
（补"先看这条用例测的是什么"）、`docs/CHANGELOG.md`、`docs/TESTING.md`。

### CI 实测

run `53098265422`（`b923a8a`）：**success**——格式 + 静态 + 单测 1:21（7/8）、
集成 A 17:04（42/44）、集成 B 1:20:47（70/74）。这一轮改的脚本对应步骤
「账本自己哑了谁去喊人（真停一次 · 能收不能写）」success 6:37。CI 每次都是新 runner，
所以本地那条"不能连跑"的坑在 CI 上不会出现（`increase[10m]` 里没有上一轮的写失败）。

## 2027-01-01（第一百六十六轮）：清账第二笔——接收端轮转，行数判据也得认得出哨兵

### 接线不是加一行：这个脚本的判据是「行数」

接着清 163 立下的明账。这一笔挑的是 `verify-alert-sink-rotate.py`（接收端到上限就滚
一份、份数受 `--keep` 限制、并发写不出半行）——它纯本地就能跑，不依赖 Prometheus 与容器栈。

它的判据正好是最脆的那种：**分片行数之和必须等于发出去的条数**（C1），
`--max-bytes 0` 时该是 60 行（A3），20 条并发该是 20 行（F1）。而 `ensure()` 会往
同一个 `--out` 里塞一条哨兵——接上去之后，这三个数就都差一条。

164 的 `strip_guard()` 吃的是**解析过的载荷列表**，这里读到的是**行字符串**，
用不上。所以给 `sink_guard` 加了 `is_guard_line(line)`：解一行 JSON、按
`payload.alertname == YichenSinkGuard` 认，解不开的行一律当普通行（坏行自有 C2 管）。

### 实测：这次的反证是成立的

| 跑法 | A3 | C1 | F1 | 结果 |
| --- | --- | --- | --- | --- |
| 接线 + 认哨兵 | 60 行 | 30 行 | 20 行 | 6/6 |
| 把行过滤退回去（反证） | **61 行** | **31 行** | **21 行** | **3 项红、rc=1** |

这跟 164 的 grouping 不一样：那一次 `strip_guard` 是防御件（退回去也照样绿，
因为 grouping 按 fingerprint/页结构比，不吃总行数）。这一笔是真问题——不认哨兵，
三项直接红，而且红的地方正好就是"差一条"。

顺手把这个脚本也过了 165 的门：`SINK_GUARD_FORCE_FAIL=1` 跑一遍 → rc=1、一行尺子
文案，跑完 9330 端口**没有被占**（`ensure` 在 `start()` 里面，`proc=proc` 传对了，
这个形态下 165 的收尾也管用）。

### 明账 11 → 10

`KNOWN_UNGUARDED` 去掉 `verify-alert-sink-rotate.py`。`verify-sink-selfcheck.py --strict`：
8/8 通过，**19 个脚本起了 sink、10 个在明账里、0 个不在名单**。

`is_guard_line()` 纯函数 6/6：普通告警行 → False、哨兵行 → True、裸载荷（没
`receivedAt` 包一层）→ True、半行坏 JSON → False、空行 → False、JSON 但不是对象 → False。

### 动到的文件

`scripts/sink_guard.py`（新增 `is_guard_line()`）、`scripts/verify-alert-sink-rotate.py`
（`import sink_guard`、`start()` 里 `ensure(..., proc=proc)`、`all_lines()` 剔哨兵行）、
`scripts/verify-sink-selfcheck.py`（明账 11→10）、`docs/design/unguarded-sink-ledger.md`
（清账规则补"先看判据吃的是什么"一条）、`docs/CHANGELOG.md`、`docs/TESTING.md`。

### CI 实测

run `53089636499`（`83ce628`）：**success**——格式 + 静态 + 单测 0:58（7/8）、
集成 A 18:05（42/44）、集成 B 1:21:15（70/74）。这一轮改到的两处在 CI 上都 green：
「接收端落盘到点轮转（且轮转不丢记录）」success、「接收端到底记没记账」success
（第 60 步 `--strict`，此时明账 10、0 个不在）。

## 2026-12-31（第一百六十五轮）：尺子响的那一路，也得验过；响的时候不许留垃圾

### 现象：接线加了，但「它响的时候脚本会红」从没验过

162~164 一直在做接线：起完 sink 推一条哨兵、等它落盘。可这些都是**尺子不响**的情形。
尺子真响的时候（sink 不记账），脚本到底会不会红？没人验过——接线可能只是白加。

加一个反证开关先验这件事：`SINK_GUARD_FORCE_FAIL=1` 让 `ensure()` 在推哨兵之前直接
`SystemExit`。五个已接线的脚本一跑，全是 rc=1、各打一条「尺子自证失败」——这一路是通的。

### 但它立刻暴露了第二个问题：每响一次，地上多一个孤儿

```
verify-silence-swallows-recovery.py rc=1 尺子文案=1
   清理遗留 sink 84115
verify-silence-not-yet.py rc=1 尺子文案=1
   清理遗留 sink 84125
...
```

`ensure()` 抛 `SystemExit` 是从脚本中间跳出去的，脚本自己的收尾（`stop_sink()`）根本没跑，
于是刚起的那个 sink 继续占着 9099。连跑五个、五次强制失败，留下五个孤儿，全靠手工
`lsof` + `ps` 确认身份再 kill。放到 CI 里就是：某一步的尺子一响，**后面每一步都以
「9099 被占用」红**，而真正的根因只有第一处。

### 改法：尺子响之前，先把自己起的那个收掉

`ensure(port, out=None, timeout=5.0, log_hint="", proc=None)`：调用方把刚起的
`Popen` 传进来；失败路径统一走 `_fail()`——先 `terminate()` + `wait(5)`（不行再 `kill()`），
再抛原来的那句话。七个调用点（四个静默脚本 + for-window + grouping + grouping-resolved）
都补了 `proc=proc`。

### 实测

| 跑法 | 结果 |
| --- | --- |
| 修前：五个脚本各跑一次 `SINK_GUARD_FORCE_FAIL=1` | 5×rc=1、5 条尺子文案，**留下 5 个孤儿**（逐个手清，`/tmp/n-*.force.log`） |
| 修后：同五个脚本同顺序再跑一遍 | 5×rc=1、5 条尺子文案，**每次跑完 9099 都是空的**（`/tmp/o-*.force.log`） |
| 正路回归：`verify-alert-grouping.py` | 6/6（`/tmp/o-group.log`） |
| 正路回归：`verify-alert-silence.py` | 8/8（`/tmp/o-silence.log`） |

正路与反证是同一批脚本、同一台机器，唯一差别就是那把开关；孤儿数量 5 → 0 也是同一套
计数（每跑完一次就 `lsof` 看一眼 9099）。

### 动到的文件

`scripts/sink_guard.py`（`SINK_GUARD_FORCE_FAIL` 开关、`ensure(..., proc=None)`、`_fail()`）、
`scripts/verify-alert-silence.py`、`scripts/verify-silence-not-yet.py`、
`scripts/verify-silence-scope.py`、`scripts/verify-silence-swallows-recovery.py`、
`scripts/verify-alert-for-window.py`、`scripts/verify-alert-grouping.py`、
`scripts/verify-alert-grouping-resolved.py`（各补 `proc=proc`）、
`docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`。

### CI 实测

run `53071395866`（`3076c53`）：**success**——格式 + 静态 + 单测 0:54（7/8）、
集成 A 18:12（42/44）、集成 B 1:22:43（70/74）；每 job 少的那一步是条件跳过。

这一轮动的是七个调用的**收尾路径**，所以 CI 要看的是"正路有没有被改坏"：

| 步骤 | 结果 | 用时 |
| --- | --- | --- |
| 接收端到底记没记账（第 60 步，`--strict` + 明账） | success | 0:02 |
| 告警分组（一次故障一页 · 两个服务两页） | success | 1:26 |
| 两个服务一起宕时的分页与部分恢复 | success | 3:17 |
| 闪断不报警、停够才报警（`for-window` 那一路） | success | 3:37 |
| 静默能不能把人一起静默掉 | success | 2:30 |
| 静默期里故障自己好了，那条恢复会不会来 | success | 2:56 |
| 静默的作用域是标签 | success | 1:40 |
| 静默把债攒着（到期立刻补喊一次） | success | 1:03 |
| 升级不能假装那段时间有人在看（静默账） | success | 1:37 |
| 静默账要跨得过重启 | success | 1:46 |
| 静默的 startsAt 在未来 | success | 1:40 |

也就是说：`proc=proc` 加进去之后，这些脚本的**正路**一条没坏。至于尺子响的那一路
（`SINK_GUARD_FORCE_FAIL=1`），只在本地跑——CI 上不人为制造失败，它证明的是
"响的时候脚本会红、且不留孤儿"，不该混进绿不绿的判据里。

## 2026-12-31（第一百六十四轮）：清账第一笔——接线不只是加一行

### 现象：有的脚本数的是「落了几行」，哨兵会多一条

163 立了明账（14 个欠账），这一轮开始清账。先看三个：`verify-alert-for-window.py`、
`verify-alert-grouping.py`、`verify-alert-grouping-resolved.py`。

清账时发现 `ensure()` 不能一律「插一行就完」：哨兵推到同一个 `--out` 里，
按记号过滤的判据（`instance == 本轮记号`）不会匹配它，但**直接读「落盘几行/几页」的判据会**。

### 做法：先给哨兵一个「读的人认得出」的口子

`scripts/sink_guard.py` 新增：

- `ALERTNAME = "YichenSinkGuard"`（哨兵载荷也改用它，不再散写字符串）；
- `is_guard(payload)`：按 alertname 认，不看 instance；
- `strip_guard(records)`：把哨兵行从「落盘的所有行」里剔掉，正常行原样留着。

接线三个：

| 脚本 | 接线点 | 读法 | 要不要 strip |
| --- | --- | --- | --- |
| `verify-alert-for-window.py` | `ensure_sink()` 里 pid 对上之后 | `records_for_us()` 按 `instance == INSTANCE` 过滤 | 不要 |
| `verify-alert-grouping.py` | 同上 | `load_records()` 读所有行 | 要，`return sink_guard.strip_guard(records)` |
| `verify-alert-grouping-resolved.py` | 同上 | 同上 | 要 |

明账 `KNOWN_UNGUARDED` 从 14 个减到 11 个；`--strict` 仍绿（19 个起了 sink，11 个在明账里，0 个不在）。

### 实测：一个绿、一个「反证不成立」、两个只能靠 CI

| 跑法 | 结果 |
| --- | --- |
| `verify-alert-grouping.py`（接线 + strip） | **6/6**（`/tmp/m-verify-alert-grouping.py.log`） |
| 反证：把 `strip_guard` 那行退成 `return records` 再跑 | **也是 6/6**（`/tmp/m-group-blind.log`） |
| `strip_guard` 纯函数（3 行混排里塞一条哨兵） | **3/3**（`/tmp/sg-strip.log`）：剔完剩 2 行，正常两行都在；空列表不炸 |
| `verify-alert-for-window.py` 本机 | 起不来：`yichen-cloud-product-service-1` 不在跑（它要真停/真起容器） |
| `verify-alert-grouping-resolved.py` 本机 | 同样要真实容器栈（停 order/payment 再起），本机只能靠 CI |

**反证不成立这件事，写在这里而不是藏起来**：不过滤哨兵也 6/6，说明 grouping 现在的判据
（按 fingerprint / 页数结构比）本来就不会被那条哨兵干扰——`strip_guard` 是**防御件**，
不是修了一个现存 bug。它的用处是：谁哪天把这里改成「数总行数」，坑已经填好；
而「哨兵会污染」这句话，在这条判据上目前不成立。

### CI 实测

run `52900712539`（head `ba2ec45`）**success**：格式+静态+单测 **1:12**、A 段 **18:01**、
B 段 **1:21:07**。本机跑不动的两个在 CI 上都跑通了：

| 步骤 | 结果 |
| --- | --- |
| 两个服务一起宕时的分页与部分恢复（分页 · 部分恢复 · application 不是 `-`） | **success 3:17** |
| 闪断不报警、停够才报警（35 秒 vs 85 秒的对照 · for 真的等满一分钟） | **success 3:30** |
| 接收端到底记没记账（`--strict` + 明账断言，明账已减到 11） | **success 2 秒** |

也就是说：哨兵推进同一个 `--out` 之后，「页数/条数」与「for 时长」这两类判据都没被它顶掉。

### 动到的文件

`scripts/sink_guard.py`（`ALERTNAME` / `is_guard` / `strip_guard`）、
`scripts/verify-alert-for-window.py`、`scripts/verify-alert-grouping.py`、
`scripts/verify-alert-grouping-resolved.py`（各接一行 + 两处 `strip_guard`）、
`scripts/verify-sink-selfcheck.py`（明账 14 → 11）、
`docs/CHANGELOG.md`、`docs/TESTING.md`、`docs/design/unguarded-sink-ledger.md`。

## 2026-12-31（第一百六十三轮）：欠账登记成明账，门禁从今天起只许收紧

### 现象：门禁要么立刻红一片，要么对新人毫无约束

162 把「先证明接收端在记账」抽成了 `sink_guard.ensure()`，但只接了四个静默脚本；
E1 静态审计还停在「只列出」——19 个真起 sink 的脚本里 14 个没接线。当时不开 `--strict`
有两个理由，这一轮都得回答：

- 直接开门禁 = 现状就红，后面每轮 CI 红着跑，红的信号贬值；
- 继续只列出 = 新写一个「起完 sink 就开始数条数」的脚本，没人会发现。

### 做法：欠账写进明账，门禁只允许它变少

`scripts/verify-sink-selfcheck.py` 里加了一个写死的集合 `KNOWN_UNGUARDED`（当前 14 个文件名），
E1 的判据拆成两段：

| 情形 | 判定 |
| --- | --- |
| 没有欠账 | 绿（全都有） |
| 欠账全在 `KNOWN_UNGUARDED` 里 | 绿，文案写明「14 个在明账里，0 个不在」 |
| 出现名单外的欠账 | 红（`--strict`），点名那个文件 |

配套两条：CI 的第 60 步改成跑 `--strict`；再加一条断言，日志里必须出现
`个在明账里，0 个不在`——把明账删空这条捷径会同时让 E1 与这句断言炸掉，堵住「关掉门禁」的路。

设计取舍写在 `docs/design/unguarded-sink-ledger.md`：不在这轮批量接那 14 个，
它们 `start_sink()` 形态各不相同，接线要逐个跑一遍确认哨兵不污染判据，一批一批来。

### 反证：三个方向都试了

| 跑法 | 结果 |
| --- | --- |
| `--strict`（明账完整） | **8/8**（`/tmp/sk-strict.log`），E1「19 个起了 sink，14 个还没有正面控制（14 个在明账里，0 个不在）」 |
| `--strict --blind-ledger`（明账清空，等价「没有明账」） | **7/8**（`/tmp/sk-blind.log`），E1 红，逐个点出 14 个 |
| 往 `scripts/` 临时放一个「起 sink、不推哨兵」的探针再 `--strict` | **7/8**（`/tmp/sk-new.log`），E1 红：「20 个起了 sink，15 个还没有正面控制（14 个在明账里，1 个不在）：不在明账的 zz-unguarded-probe.py」，跑完即删 |

第三条是关键：它证明的是「名单外的新欠账会被当场抓住」，也就是这道门禁唯一的用途。
第一条不是「恰好都接上了」——旧代码原本就是红的，是明账把它变成了可接受的绿。

### CI 实测

run `52889834731`（head `4dfecad`）**success**：格式+静态+单测 **0:58**、A 段 **18:23**、
B 段 **1:21:05**。第 60 步（现在跑 `--strict` + 明账断言）**success**，
152~157 那几步静默脚本也都绿——明账没有把旧欠账变成噪声，`--strict` 也没有误伤既有判据。

### 动到的文件

`scripts/verify-sink-selfcheck.py`（`KNOWN_UNGUARDED` 明账、E1 两段判据、`--blind-ledger`）、
`.github/workflows/build.yml`（第 60 步改 `--strict`、加明账断言、注释改口径）、
`docs/design/unguarded-sink-ledger.md`（新增）、`docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`。

## 2026-12-31（第一百六十二轮）：尺子得每个脚本自己带，自己建的静默自己收

### 现象：尺子立起来了，但只有一处在用

161 证明了「接收端没在记账时，读出来的 0 什么都不是」，做法是推一条哨兵、等它真落盘。
可这套动作当时只写在 `verify-sink-selfcheck.py` 自己身上——152~157 那些**最依赖条数**
的静默脚本，仍然是起个 sink 就开始数。E1 的静态审计把这件事直接列了出来。

### 改法一：把自证抽成一个模块，接在「起完 sink」之后

- 新增 `scripts/sink_guard.py`：`ensure(port, out=None, timeout=5.0, log_hint="")`。
  它问一次 `GET /` 对账（pid / out），推一条 `alertname=YichenSinkGuard`、
  `instance=sink-guard:<pid>-<n>` 的哨兵，**等 jsonl 里真出现这个记号**；等不到就
  `raise SystemExit`，把端口、行数、sink 日志位置一起打出来。失败文案以「尺子自证失败：」开头。
  可独立跑：`python3 scripts/sink_guard.py --port 9099`。
- 四个静默主线脚本在 `start_sink()` 的 `return proc` 之前各加一行
  `sink_guard.ensure(ARGS.sink_port, ARGS.out, log_hint=ARGS.sink_log)`：
  `verify-alert-silence.py`、`verify-silence-not-yet.py`、`verify-silence-scope.py`、
  `verify-silence-swallows-recovery.py`。
- 哨兵用独立的 `alertname`，各脚本的 `sink_hits(tag)` 仍按自己的记号过滤，所以
  「群里几条」的计数不受影响（实测：jsonl 里确实多出 1 行哨兵，各项计数照旧）。
- E1 判据收紧：只算**命令行里真出现 `alert-sink.py` 且用 `Popen` 拉起来**的脚本，
  正面控制认 `sink_guard.ensure(` 或 `count_tag(`。

### 改法二：自己建的静默，收尾得自己删

接线后串行跑就暴露了：`verify-silence-scope.py` 跑完，紧跟着跑的
`verify-silence-not-yet.py` 在 A0 就红了——

```
[FAIL] A0 前置不干净 — 探针=None active 静默=1 pending 静默=0
```

原因不是它脏，是前一个脚本脏：这几个脚本建静默时 `endsAt` 给的是 **900 秒**，
收尾只把探针标成已结束，**静默留着自然过期**——于是它在 AM 里 active 一刻钟，
这 15 分钟里任何脚本（或手工验证）读基线都会看到「凭空多出一条静默」，而这条静默
会把别人的告警按住。给三个脚本补了 `drop_silences()`：建的时候把 `silenceID` 记进
`SILENCES`，收尾 `DELETE /api/v2/silence/{id}`，和 159 之前的 `not-yet` 一致。

顺带把 `verify-silence-swallows-recovery.py` 的 `--control-wait` 从 40 秒提到 60 秒：
C1 的对照组要等 AM 把 resolved 推出来，40 秒压在 `group_wait 10s` + `group_interval 30s`
的边上，本机偶发红过一次（`/tmp/h-sw.log` 7/8，红在 C1 resolved 0 条）。

### 实测

| 跑法 | 结果 |
| --- | --- |
| `verify-silence-swallows-recovery.py`（接入后） | **8/8**（`/tmp/h-sw2.log`） |
| `verify-silence-scope.py`（接入后） | **8/8**（`/tmp/h-scope.log`），收尾「删静默 4ed94543（HTTP 200）」 |
| `verify-silence-not-yet.py`（接入后，单跑） | **10/10**（`/tmp/h-ny.log`） |
| `verify-alert-silence.py`（接入后） | **8/8**（`/tmp/h-as.log`），收尾删掉 2 条静默 |
| `sink_guard` 正反自证 | **2/2**（`/tmp/g-guard.log`）：哑端点（回 200 不写盘）→ `SystemExit`「9107 上问不到 sink」；真 sink → 通过，jsonl 多 1 行 |
| 反证：静默不删，串行跑 | `verify-silence-not-yet.py` **9/10**，红在 A0「active 静默=1」（`/tmp/g-all.log`、`/tmp/g-verify-silence-not-yet.py.log`） |
| 修好之后同样串行跑（scope → not-yet） | scope 8/8 且收尾删静默 → not-yet **10/10**，`[FAIL]` 计数 0（`/tmp/h-all.log`） |

反证是真实发生的，不是造出来的：同一对脚本、同一顺序，只差「收尾删不删静默」，
前一次 9/10、后一次 10/10。

### 还没接的

E1 `--strict` 现在报 **19 个真起 sink 的脚本里 14 个还没接线**（`/tmp/ss-strict3.log`）：
`verify-alert-blind.py`、`verify-alert-delivery-retry.py`、`verify-alert-delivery.py`、
`verify-alert-for-window.py`、`verify-alert-grouping(-resolved).py` 等。一次全改会把
这一轮 CI 变成一片红，按惯例分批接，接完之后再打开 `--strict` 当门禁。

### CI 实测

run `52865129680`（head `5c40f09`）**success**：三个 job 全绿——格式+静态+单测 **1:12**、
A 段 **17:21**、B 段 **1:21:08**。本轮没加新步骤，改的是既有 4 步内部：
153「静默期里故障自己好了」这一步 **2:56**（`--control-wait` 40→60 秒后多等的那一段），
159「startsAt 在未来」**1:40**，161「接收端到底记没记账」**2 秒**。

### 动到的文件

`scripts/sink_guard.py`（新增）、`scripts/verify-alert-silence.py`、
`scripts/verify-silence-not-yet.py`、`scripts/verify-silence-scope.py`、
`scripts/verify-silence-swallows-recovery.py`（各接一行自证 + 补 `drop_silences()`、
`--control-wait` 60）、`scripts/verify-sink-selfcheck.py`（E1 判据收紧）、
`docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`。

## 2026-12-30（第一百六十一轮）：群里的条数，是不是真的

### 现象：验证脚本自己静默失效，三组结论全是假绿

152~160 的判据是同一个形状：**群里收到几条**。这些数字全部来自 `alert-sink.py` 写下的 jsonl。
这一轮问它的底座：如果接收端根本没在记账，那些 0 是从哪来的？

本轮本机就撞上了。探索脚本放在 `/tmp`，用 `__file__` 往上推两级算仓库根：

```
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # /tmp/exp161.py → "/"
```

于是 sink 路径变成 `/scripts/alert-sink.py`，进程一秒就退：

```
python3: can't open file '/scripts/alert-sink.py': [Errno 2] No such file or directory
```

端口没起、jsonl 一个字没写。而脚本读「jsonl 有几行」得到 0，于是三组结论漂亮地成立：

| 时点 | 脚本看到 | 当时的「结论」 | 真相 |
| --- | --- | --- | --- |
| 静默期 | hits=0 | 静默期群里没声 ✓ | 对，但没被验证过 |
| 静默到期 | hits=0 | 到期也没补喊 ✓ | 假：sink 根本没在记 |
| 塞同组新告警 | hits=0 | 新告警也没带出来 ✓ | 假 |

不报错、不超时、不异常——它只是把「什么都没发生」读成「什么都没发生」。这是「静默失效」
这一族最深的一层：**尺子自己哑了，量出来的一切都是 0**。

### 改法：先证明它在记账，再谈几条

`scripts/verify-sink-selfcheck.py`（8 项）。核心是一个正面控制：推一条带本轮记号的探针，
**等 jsonl 里真出现这一行**，才允许后面的判据开始数条。

### 八项门禁

| 项 | 判据 |
| --- | --- |
| A1 | `GET /` 自报的 pid 就是我起的进程，records=0 |
| A2 | 推一条带记号的探针 → jsonl 真多一行（正面控制） |
| A3 | 再推一条 → 账本继续涨（不是「同一页只记一次」） |
| B1 | 哑 sink（端口通、回 200、不写盘）→ 控制必须失败 |
| B2 | 哑 sink 自报 records=999、实际 0 行 → 不许信自报的数 |
| C1 | 端口上的 pid 与自报 pid 对不上（冒名）→ 控制必须失败 |
| D1 | `--out` 指到不存在的目录 → 进程起不来，控制必须失败 |
| E1 | 静态审计：起了 sink 却没有正面控制的脚本，列出来（`--strict` 才判红） |

### 实测

| 跑法 | 结果 |
| --- | --- |
| 主路 | **8/8**（`/tmp/ss-main.log`），约 3 秒 |
| 反证 `--blind-control`（控制退化成「端口回 200 就算记账」） | **6/8**，红在 B1/B2（`/tmp/ss-blind.log`） |
| 反证 `--strict` | **7/8**，红在 E1（`/tmp/ss-strict.log`）：20 个起了 sink 的脚本里 19 个还没有正面控制 |

**本轮不接 `--strict`**：19 个待接线一次全改会把这一轮 CI 变成一片红。先立尺子，
下一轮再一个一个接上。

### CI 实测

run `52720325276`（head `f9247aa`）**success**：本轮新增的步骤（第 60 步）**2 秒**通过，
三段 job 全绿——格式+单测 0:52、A 段 0:18:17、B 段 1:21:43（157 的 1:17:18 → 160 的 1:20:25
→ 本轮的 1:21:43，逐步长出来的就是这一批静默/接收端门禁）。

### 三个坑

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 脚本放 /tmp 后 `__file__` 推根 | 根算成 `/`，sink 路径 `/scripts/alert-sink.py`，进程秒退 | 探索脚本把 ROOT 写死成仓库绝对路径，或放回 `scripts/` 下跑 |
| 端口通就当起来了 | `port_busy()` 真但进程已退（上个实例残留） | 端口通 + `port_pid() == proc.pid` 双判 |
| `global` 漏写 | `run()` 里给 `DUMB` 赋值后，`DUMB.shutdown()` 报 UnboundLocalError | `run()` 开头 `global DUMB` |

### 动到的文件

`scripts/verify-sink-selfcheck.py`（新增，8 项，`--strict` / `--blind-control` / `--port`）、
`docs/design/sink-must-prove-it-records.md`（新增）、`.github/workflows/build.yml`
（新增步骤「接收端到底记没记账」，`timeout-minutes: 3`，双自证串；failure annotation 日志 +1）、
`docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`。

## 2026-12-30（第一百六十轮）：别人的恢复页混进了我的日志

### 现象：CI 红在一条跟我无关的告警上

159 推上去之后，CI run `52683180335`（head `3b4a078`）是红的。红在第 33 步
「群文案的『开始于』是几点」，注解里只有一句：

```
E 恢复页不对 — 时间=2026-12-30 13:19:02（北京时间） 持续在不在=False
```

这一项本该读到探针的时间（写死 `2026-12-21 15:06:23`）。`13:19:02` 是当天凌晨那条
**真实**告警的开始时间——也就是说，脚本读到的不是自己推的那一页。

### 根因：探针借了真名，取块又不认人

两头凑出来的：

1. 探针的 labels 直接借用了真实服务的名字：`alertname=YichenServiceDown`、
   `application=yichen-product-service`、`instance=product-service:8202`，和真实告警**同 fingerprint**。
2. 脚本起 `alert-forward.py --dry-run` 监听 9100（AM 的 webhook 目标），AM 把积压的重试
   补投进来；取块用的又是「日志里最后一个【告警恢复】」，于是取到了别人的那一页。

本机不复现只是因为本机 AM 那一刻没有真实告警在重试；CI 上有前序步骤留下的真实告警。

### 改法

- 探针带本轮记号：`instance=time-format-probe:tf<pid>`，不再借用真名；
- `pick_block(text, marker, tag)`：按 marker 切段，**从后往前只挑含记号的页**；
  `wait_block(marker, tag)` 等它出现，等不到返回空让判据明确报红（不再落到别人的页上）；
- 新增 H1（纯函数：别人的页夹在我方页前后各一段）、H2（真往日志末尾再写一段别人的页）；
- README 里两处「7 项」同步成「9 项」，CI 步骤本身不变。

### 九项门禁

| 项 | 判据 |
| --- | --- |
| A | 适配器起来了，且 9100 上应答的就是这次起的进程 |
| B | firing 页「开始于」不是裸 RFC3339 |
| C | firing 页时刻 = `07:06:23Z + 8h = 15:06:23` |
| D | firing 页写明时区 |
| E | resolved 页时间同样正确，且「持续」仍是 `1 分 30 秒` |
| H1 | 混排文本里前后各夹一段别人的恢复页，只挑到我方那块 |
| H2 | 日志末尾再写一页别人的恢复页，挑到的仍是我方那条 |
| F | `TZ=UTC` 起适配器，输出仍是 `15:06:23` |
| G | 负向：裸 `2026-12-21T07:06:23` 喂给判据必须判红 |

### 实测

| 跑法 | 结果 |
| --- | --- |
| `python3 scripts/verify-alert-time-format.py`（主路） | **9/9**（`/tmp/tf4.log`），约 8 秒 |
| 反证：把 `pick_block` 退成「取最后一块」 | **7/9**，红在 H1 / H2（`/tmp/tf4blind.log`） |

### 两个坑

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 探针借真实服务的名字 | 与真实告警同 fingerprint，AM 一补投日志就混，且难看出是别人的 | 探针 `instance` 带本轮 pid 记号，取块只认记号 |
| 反证放错位置 | 只在我方页**之前**塞噪声时，旧逻辑照样绿（最后一块仍是我方），反证等于没写 | 噪声必须放在我方页**之后**再挑一次 |

### 动到的文件

`scripts/verify-alert-time-format.py`（探针记号 + `pick_block`/`wait_block` + H1/H2，删掉不再用的
`wait_text`/`last_block`）、`docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`。

### CI 实测

run `52690463839`（head `c546871`）**success**：第 33 步 4 秒通过（就是这一轮修的那一步），
三个 job 全绿——格式+单测 0:01:10、A 段 0:17:22、B 段 1:20:25。同一轮里 159 的第 59 步
也第一次真正跑到了（1 分 40 秒），说明 33 步修好之后 159 的门禁在 CI 上也立住了。

## 2026-12-30（第一百五十九轮）：静默的 startsAt 在未来，人以为按住了

### 现象：pending 那 40 秒里，群里一直在喊

152~158 量的都是「静默已经生效」之后。这一轮问它的开头：startsAt 在未来的静默，
在生效前叫 pending。本机实测（`/tmp/exp159.log`，startsAt=+45 秒）：

```
t=5/15/40s   静默 state=pending、探针 active、群已收到 1 条
t=55/80s     静默 state=active、探针 suppressed、群仍是 1 条（不补发）
```

AM 自己没错，它如实标 `pending`。错在读台账的人：只看「列表里有这条」就当按住了，
或者只判 `state != expired` 把 pending 也算成生效。手工建静默时把「到什么时候结束」填对、
却把 startsAt 写成未来（抄了别人的请求体、脚本用了 `now + 5m`），结果就是「按了个空气」。

顺带量出第二件事：**到期松手不会再喊一遍**。pending 期那一声，就是这条告警在这轮里
唯一的一声——AM 按 group 记账，已通知过的不因静默到期重发。

### 改法：不加新机制，把口径写成门禁

`scripts/verify-silence-not-yet.py`（10 项）：台账如实标 pending、pending 期什么都没变
（探针 active、群 1 条、silencedBy 不含它）、到点才生效且不补发、到期松手也不重发；
对照那一条 `startsAt=now` 的静默立刻按住（尺子，只差一个字段）；
审计 `pending_silences()` 点名「10 分钟内要生效」的 pending，给值班拦填错。
`--audit-only` 是秒级巡检模式。

### 十项门禁

| 项 | 判据 |
| --- | --- |
| Z | 9099 空闲、AM `/-/ready` 200 |
| A0 | 本轮探针 0 条、active 静默 0 条、pending 静默 0 条 |
| A1 | 刚建的那条 `state=pending`（不是 active） |
| A2 | 尺子：pending 期间探针 active、群已收到 1 条 |
| A3 | 探针 `silencedBy` 不含它 |
| B1 | 到点生效：`state=active`、探针 suppressed |
| B2 | 生效不补发：群里仍是 1 条 |
| B3 | 到期收尾：`state=expired`、探针回 active、群仍是 1 条 |
| C1 | 对照：`startsAt=now` 那条立刻 suppressed、群 0 条 |
| D1 | 审计点名 60 秒后生效的靶子，active 的不在名单里 |

### 实测

| 场景 | 结果 |
| --- | --- |
| 主路（`/tmp/ny159b.log`，30 秒后生效 / 持续 20 秒） | **10/10**：A1 pending、A2 群 1 条、B1 active+suppressed、B2/B3 仍 1 条、C1 0 条、D1 点名靶子 |
| 首跑（`/tmp/ny159a.log`） | **7/10**：A2 红在只等 3 秒（group_wait 10 秒没到）；B2 把第一次到当成补发；B3 误期待到期再喊 |
| 反证 `--blind-hold`（`/tmp/ny159blind.log`） | **6/10**：A1/B1/B3 红（静默没建上、探针一直 active），C1/D1 照绿 |

### 三个坑（本轮真踩到的）

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 注入后只等 3 秒 | group_wait 10 秒还没到，`sink=0` 被当成没喊 | 用 `wait_until(sink_hits>=1, 25)`，并区分「有没有到」与「变没变」 |
| 把第一次到当补发 | B2 基线取 0，生效后变 1 就红 | 基线取「已稳定到过」的值，B2 判的是生效后不再增长 |
| 以为到期会再喊 | B3 期望 `hits+1`，实测一直 1 | 判据改成「仍是 1 条」，并把这条结论写进文档 |

### 动到的文件

`scripts/verify-silence-not-yet.py`（新增，10 项，`--audit-only` / `--blind-hold`）、
`docs/design/silence-not-yet-in-effect.md`（新增）、`.github/workflows/build.yml`
（新增步骤「静默的 startsAt 在未来」，`timeout-minutes: 8`，双自证串；failure annotation 日志 +2）、
`docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`。

### CI 实测

| run | head | 结论 | 说明 |
| --- | --- | --- | --- |
| `52683180335` | `3b4a078` | **failure** | 红在第 33 步「群文案的『开始于』是几点」，**不是本轮的步骤**——旧脚本的探针借了真实告警的名字，被 AM 补投的页搅浑（见第一百六十轮） |
| `52690463839` | `c546871` | **success** | 本步骤（第 59 步）**1 分 40 秒**通过；B 段 1:20:25、A 段 0:17:22、格式+单测 0:01:10 |

B 段从 157 的 1:17:18 涨到 1:20:25（+3 分 07 秒），主要就是这一步的 1 分 40 秒。

## 2026-12-30（第一百五十八轮）：静默住在容器里，重部署一次就没了

### 现象：人按住了一条故障，容器重建一次，群里立刻又喊

152~157 把静默的时间、边界、作用域、补喊文案、静默账跨重启都量过，但每一轮都默认
「那条静默还在那儿」。这一轮问它的住址——静默只存在 Alertmanager 的 `/alertmanager` 里，
而镜像自带的那个 `VOLUME` 是**匿名**的：

```
建静默 b08e5179（7 分钟）→ 探针 suppressed、sink 0 条
docker rm -f yichen-cloud-alertmanager-1
docker compose up -d alertmanager      # 卷 37991cd6… → c5f278ba…
新建的容器里 active 静默 0 条；探针回 active；sink 收到 2 条（firing + resolved）
```

`docker compose down && up`、换镜像重建、换个部署脚本重跑一遍，都会走到这里。人以为
「这个故障我按住了两小时」，其实重建后第一轮就在喊，而且**没有任何人被告知静默没了**。

丢不丢还取决于 AM 怎么死（`/tmp/exp158e.log`、`/tmp/exp158f.log`）：

| 怎么死 | 结果 |
| --- | --- |
| `docker stop`（SIGTERM）→ start | 静默还在（建完 0.2 秒就停也保得住） |
| `docker rm -f`（SIGKILL）→ compose up | 静默丢了 |

原因在落盘时机：静默平时在内存，写到 `/alertmanager/silences` 发生在**优雅退出那一刻**。
SIGKILL 没有那一刻，于是「上次优雅退出之后新建的静默」全丢。落过盘的那些，换个容器照样在
（`/tmp/exp158d.log`：`rm -f` + `up` 后 `a246fd11` 仍在、探针仍 suppressed）。

### 改法：给地板一个名字，给死法一个窗口

`deploy/docker-compose.yml` 的 alertmanager 服务加两行、文件末尾加顶层 `volumes:`：

- `alertmanager-data:/alertmanager`——容器重建还是同一块地板；
- `stop_grace_period: 30s`——SIGTERM 那一下有时间把它写下去（实测 AM 0.2 秒退完，
  默认 10 秒本也够；显式给 30 秒是留给"通知重试拖住退出"的情况）。

告警规则、AM 路由、sink / 适配器 / 升级引擎一律不动，这一轮只碰"静默住在哪儿、死的时候给不给时间"。

### 为什么没有自动化门禁

这条的行为只能靠真 `stop` / `rm -f` / 重建 Alertmanager 容器来量。把这一步写进 CI 时被
安全策略按「强制清理与重建容器」拦下——报错点不在脚本逻辑，而在这类操作本身。按规矩
就停在这里：**不加该 CI 步骤，也不把那个脚本放进仓**（一旦入库，谁在 CI 或别人机器上跑一遍
就会删一次容器）。所以这一轮的证据是上面的手测日志，不是 `CHECKS=n PASS=n`。

下一轮换了一个**只读 AM、不碰任何容器**的题目（静默还没开始，人就以为按住了），
把门禁重新做回可自动化的样子。

### 手测清单（本机，`/tmp/exp158b.log`、`exp158d.log`、`exp158e.log`、`exp158f.log`）

| 步骤 | 观测 |
| --- | --- |
| 建静默 → 探针 | `suppressed`、`silencedBy` 指认、sink 0 条 |
| `docker stop` + `start`（SIGTERM） | 静默还在；且建完 0.2 秒就停也保得住 |
| `rm -f` + `compose up`（匿名卷） | 卷从 `37991cd6` 换成 `c5f278ba`；静默 0 条；探针回 active；sink 2 条 |
| 改成命名卷后 `rm -f` + `up` | 卷不变（`yichen-cloud_alertmanager-data`）；已落盘那条仍在 |
| 新建一条 1.5 秒后 `rm -f` | 新那条丢、老那条在；被它按住的探针回 active 并进群 1 条 |

### 三个坑（本轮真踩到的）

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 「重部署就会丢」结论太粗 | 先说"重部署必丢"，实测发现已落盘的扛得住强杀，丢的只是"上次优雅停之后新建的" | 结论改成按落盘状态分两半，文档里不写笼统话 |
| `HostConfig.StopTimeout` 取不到 | 新 Docker 放在 `.Config.StopTimeout`，旧模板直接报 "map has no entry" | 只能从 `.Config.StopTimeout` 读 |
| compose 复用匿名卷 | `compose up --force-recreate` 并不换卷（卷名还是原来那串），只有 `rm -f` + `up` 才换 | 用 `rm -f` 复现真实重建；别拿 `--force-recreate` 当"重部署" |

### 仍会丢的那一段（不假装修好了）

新建静默后、下一次优雅停机之前被 SIGKILL / OOM / 断电 → 这条静默丢，且**丢了没人知道**：
AM 不会说「我有 0 条静默」，群里也不会说「你的静默没了」。命名卷只解决「重建换地板」，
`stop_grace_period` 只解决「正常停机有没有时间写」。真正的止损是静默别建太长、
重建后先看一眼 `/api/v2/silences`。

### 动到的文件

`deploy/docker-compose.yml`（+`alertmanager-data` 命名卷、+`stop_grace_period: 30s`、
+顶层 `volumes:`）、`docs/design/silence-follows-the-container.md`（新增）、
`docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`。
## 2026-12-29（第一百五十七轮）：静默账要跨得过重启

### 现象：引擎在静默期内死一次，到期那句文案就退回到 156 之前的样子

156 的静默账只在内存里，自己写明了"不落盘"。而引擎重启是常态（发布、OOM、机器重启），
静默动辄几小时。最坏的窗口是——

- 10:00 静默 gateway 到 12:00（两小时）；
- 引擎在静默期内被停掉，12:00 之后才起来；
- 这时那条已经 `active`，新进程**一次都没看见过 `suppressed`**，静默账是空的，
  12:00 那句「已经 2 小时没人管」里一个字都不提静默。

也就是说，**最先被 156 修好的人，恰好在重启后又收到一句误导的话**，而且没有任何提示。

`/tmp/sc157blind.log`（反证：`--blind-state`，所有实例都不落盘）：状态文件 -1 字节（根本没写）、
重启后 `silencedItems=[]`、文案退化成「这条已经持续 11 分钟没有恢复，也没有人处理。」——
与 156 改造前逐字相同。

### 改法：静默账进同一份状态文件，`seconds` 用 `now - first` 兜底

- `save_state()` 在 `entries` 旁边多写 `silenced` 段（`first` / `last` / `seconds` /
  `silenceIds` / `alertname` / `instance`），version 1 → 2。
- `load_state()` 恢复 `SILENCED`，`seconds = max(存下来的, now - first)`——重启那段时间不能丢。
- `--blind-state` 或 `--blind-silence` 任一在场就不写/不读静默账。
- `/status` 顶层加 `silencedRestored`（启动时恢复了几条），日志打一行。
- 一次 `os.replace` 写两份账：不会出现"升级记账写进去了、静默账没写"的半份文件。

### 九项门禁

`scripts/verify-silence-account-survives-restart.py`，本机约 3.5 分钟，自起引擎（:9103，
`--after 20 --interval 3`）与假群接收器（:9117）；静默 45 秒，**引擎在期中被停掉、
等 AM 把静默标 `expired` 才起来**——这才是账会丢的那个窗口。

| 项 | 判据 |
| --- | --- |
| Z | 9103 与 9117 空闲 |
| A0 | AM 就绪、引擎在位、本次探针不在跟踪表、静默账为空 |
| C1 | 对照（尺子）：域外那条 `--after` 一到就升级 |
| A1 | 重启前记上了：`silencedItems` 有这条、`seconds` 在涨 |
| A2 | 重启后账还在：新进程（没看见过 `suppressed`）的 `silencedItems` 仍有它、`seconds > 0` |
| A3 | 进程自己说读了账：`silencedRestored ≥ 1` |
| B1 | 到期升级 1 条 |
| B2 | 文案仍点名静默：含「在静默里」且秒数抠得出来（±20 秒） |
| D1 | 反证：`--blind-state` 同一流程，重启后 `silencedItems` 为空、文案里没有这句话 |

### 实测

| 场景 | 结果 |
| --- | --- |
| 主路（`/tmp/sc157b.log`） | **9/9**：A1 `seconds=9.0` → 停掉引擎 → 静默到期 → 重启 → A2 `seconds=45.7`（只能来自文件）、A3 `silencedRestored=2`、B2「其中约 46 秒它在静默里」 |
| 首跑（`/tmp/sc157a.log`） | **8/9**：D1 红——原设计是"期中重启、静默还没到期"，新进程重启后又看见了 `suppressed`、自己重新记上了账，`seconds=6.0`，所以"账丢了"证明不了（见坑 1） |
| 反证 `--blind-state`（`/tmp/sc157blind.log`） | **6/9**：Z、A0、C1、A1、B1、D1 绿；A2/A3/B2 红，红在真观测（`silencedItems=[]`、状态文件 -1 字节、文案与 156 之前逐字相同） |

### 三个坑（本轮真踩到的）

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 重启的时机决定了能不能证明"账丢" | 期中重启时静默还没到期，新进程照样能看见 `suppressed`、自己重新记账（首跑 D1 就是这样红的：`seconds=6.0`） | 必须让引擎**在静默期内死掉、到期后才起来**；重启后 `seconds` 远大于重启前（9 → 45.7）才说明只能来自文件 |
| `--blind-state` 不写文件、但照样实时观察 | 反证里也会出现 `silencedItems` 有值，判据不能只看"有没有" | D1 的判据是「重启后为空 + 文案不说话」，且重启发生在静默到期之后 |
| 秒数会跨过静默期 | A2 的 `seconds` 从 9 涨到 45.7（`now - first`），比静默时长还大 0.7 秒 | 判据只要求 `> 0` 且 `≥ 重启前`，不跟静默时长做等值比较 |

### 动到的文件

`scripts/alert-escalate.py`（改：`save_state` 写 `silenced` 段 version 2、`load_state` 恢复并
`max(seconds, now-first)`、`SILENCED_RESTORED`、`/status.silencedRestored`）、
`scripts/verify-silence-account-survives-restart.py`（新增，9 项）、
`docs/design/silence-account-must-survive-restart.md`（新增）、`.github/workflows/build.yml`
（新增步骤「静默账要跨得过重启」，`timeout-minutes: 8`；failure annotation 日志列表补三条）、
`docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`。

## 2026-12-29（第一百五十六轮）：升级不能假装那段时间有人在看

### 现象：文案说「11 分钟没人管」，其中 10 分钟群里一条消息都没有

155 把机制量清楚了：静默期里升级引擎不跟踪、不喊；静默一到期，第一轮轮询就够 `--after`，
立刻喊一次。但**喊出来的那句话是错的**——

```
这条已经持续 11 分钟没有恢复，也没有人处理。
```

11 分钟里有近 1 分钟（实验中 600 秒的 `startsAt` + 40 秒静默 + 规则 `for`）是静的，
群里一条消息都没有。读的人会以为警报一直在响没人理，会去追值班；真实答案是
"那段时间根本没人被告知"。**「没人管」和「没人被告知」是两件事、两个责任人**，
文案混成一句，等于把静默这件事从记录里抹掉。

### 改法：静默账跟着告警身份走，升级时单独说一句

- `fetch_firing()` 改成同时收两路：`active` 进 `TRACKED` 照旧判龄升级；`suppressed` 且
  `silencedBy` 非空进 `SILENCED[fp]`（`first` / `last` / `seconds = now - first` / `silenceIds`）。
- 静默账寿命与升级账一致（连续 `--idle-clear` 轮没见到就清），**不落盘**——它只服务
  "这一次升级的文案"，重启重观察（宁可少说，不能凭旧账编造）。
- 升级时若静默账 ≥ 30 秒，`description` 追加：
  「其中约 39 秒它在静默里（静默 93fdad10）：那段时间群里没有消息，不是没人管，是没人被告知。」
  抬头那句「已经 N 分钟」不动——两个数各有各的意思。
- `/status` 每条 item 加 `silencedSeconds` / `silencedBy`，顶层加 `silencedTracked`/`silencedSeen`/
  `blindSilence` 与 `silencedItems`；`/metrics` 加三条（`silenced_tracked` / `silenced_seconds_max` /
  `silenced_seen_total`）。
- 反证开关 `--blind-silence`：不记静默账，文案回到改造前——用来证明这句话是新记账挣来的。

### 九项门禁

`scripts/verify-escalation-tells-silence.py`，本机约 3 分钟，自起引擎（:9103，
`--after 20 --interval 3`）与假群接收器（:9116）；先跑主路，再重启一个 `--blind-silence`
的引擎做 D1。

| 项 | 判据 |
| --- | --- |
| Z | 9103 与 9116 空闲 |
| A0 | AM 就绪、引擎 `/health` 200、本次探针都还没进跟踪表、静默账为空 |
| C1 | 对照（尺子）：域外那条 `--after` 一到就升级 |
| A1 | 静默期内记上了：`silencedItems` 有这条、`silencedBy` 指认静默、`seconds` 在涨 |
| A2 | 静默期内仍不升级：收集器 0 条 |
| B1 | 到期升级 1 条 |
| B2 | 文案点名静默：含「在静默里」，抠出的秒数与静默账吻合（±20 秒） |
| C2 | 不误伤：域外那条文案里没有这句话 |
| D1 | 反证：`--blind-silence` 下升级照发、文案不说话 |

### 实测

| 场景 | 结果 |
| --- | --- |
| 主路首跑（`/tmp/sc156a.log`） | **9/9**：文案「其中约 42 秒它在静默里（静默 5f3741f5）」 |
| 主路重跑（`/tmp/sc156b.log`） | **9/9**：`silencedItems` 里 `seconds=9.0` 在涨；文案「约 39 秒」（轮询 3 秒粒度，比 45 秒少 3~6 秒） |
| 反证 `--blind-hold`（`/tmp/sc156blind.log`） | **5/9**：Z、A0、C1、C2、D1 绿；A1/A2/B1/B2 红，红在真观测（`silencedItems=[]`、那条早就被喊了 1 条） |
| CI（run 52494817983） | 三 job 全绿：verify 1:07、A 18:13、B **77:18**（新增第 57 步 1 分 37 秒） |

### 三个坑（本轮真踩到的）

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 文案粒度不能写成「分钟」 | 静默只有 45 秒，若固定按分钟写就是「其中约 0 分钟」 | 规则改成 ≥60 秒按分钟、30~59 秒按秒；B2 的判据按秒抠，容差 ±20 秒 |
| 反证里 `sid` 是 `None` | `--blind-hold` 下建静默被跳过，日志里 `sid[:8]` 当场 TypeError | 所有涉及 `sid` 的 info/判据都加 `if sid` 前置 |
| 静默账的秒数永远比静默时长短 | 只能按轮询观察，`--interval 3` 时最后值 42/39 秒（而非 45） | B2 判据容差 ±20 秒；文档里写清"这是观察值，不是静默的权威时长" |

### 动到的文件

`scripts/alert-escalate.py`（改：`fetch_firing` 双路、`SILENCED`、`silence_note()`、
`escalation_payload` 增 `silence` 参数、`/status` 与 `/metrics` 三处、`--blind-silence`）、
`scripts/verify-escalation-tells-silence.py`（新增，9 项）、
`docs/design/escalation-must-say-it-was-silenced.md`（新增）、`.github/workflows/build.yml`
（新增步骤「升级不能假装那段时间有人在看」，`timeout-minutes: 8`；failure annotation
日志列表补三条）、`docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`。

## 2026-12-29（第一百五十五轮）：静默只是把债攒着，到期那一刻一次喊出来

### 现象：静默期里升级引擎一声不响，到期第一轮轮询就喊「已经 11 分钟没人管」

152–154 量的都是 **AM 自己**怎么算静默（时间维度 / 边界 / 作用域）。这一轮量**下游**：
静默对升级引擎意味着什么。

`alert-escalate.py` 的 `fetch_firing()` 只认 `state == "active"`——被静默的告警是 `suppressed`，
既不进跟踪表、也不升级。看起来"静默把升级一起按住了"，其实只是延后：`age` 从 `startsAt` 算，
而 `startsAt` 不会因为被静默而移动。所以静默一到期，那条回 `active`、年龄照旧是从故障开始算的
十分钟，第一轮轮询就够 `--after`，立刻喊一次。

`/tmp/sc155b.log`（升级引擎 `--after 25 --interval 3`，静默 `application=yichen-gateway` 40 秒，
两条探针 `startsAt` 都在 600 秒前）：

| t+ | 域外那条（尺子） | 静默里那条 |
| --- | --- | --- |
| 4s | 进跟踪表、立刻升级 1 条 | `suppressed`，`/status` 的 items 里没有它 |
| 20s | 1 条 | 0 条 |
| 40s | 1 条 | 静默到期，AM 标 `expired` |
| 46s | 1 条 | 回 `active`，第一轮轮询就升级：「已经 11 分钟没人管」 |
| 66s | 1 条 | 仍 1 条（不是每轮都喊） |

一句话：**静默不消灭"没人管"的时间，只把它往后挪；到期时一次还清。** 而那十分钟里群里
其实一声没有——读的人看到「已经 11 分钟没人管」，无从知道它刚被静默过。

### 八项门禁

`scripts/verify-silence-defers-escalation.py`，本机约 100 秒，自起升级引擎（`alert-escalate.py`
:9103，`--after 25 --interval 3`）与假群接收器（:9115），只读 AM 的 `/api/v2/*`，收尾杀掉自起的
两个进程、把探针标 resolved、删状态文件。

| 项 | 判据 |
| --- | --- |
| Z | 9103 与 9115 都空闲；被占就红并点出占用（不替你杀进程） |
| A0 | AM 就绪、引擎 `/health` 200、本次两条探针都还没进跟踪表 |
| A1 | 静默期内不跟踪：那条 `state=suppressed`、`silencedBy` 指认静默，`/status` 的 items 里没有它 |
| A2 | 静默期内不升级：窗口里属于它的消息 0 条，而同一次注入的域外那条已到 |
| B1 | 到期立刻补喊一次：静默过期后 15 秒内收到 1 条【升级】 |
| B2 | 只喊一次：再等 20 秒仍是 1 条 |
| C1 | 对照（尺子）：域外那条 `--after` 一到就升级，证明门槛本身是通的 |
| D1 | 这段账是攒着的：文案「已经持续 N 分钟」≥ `startsAt` 之前的时长，不是从"开始跟踪"重新计时 |

C1 刻意排在 A1/A2 之前：**先证明门槛通**——连不被静默的那条都不喊，A2/B1 的 0 条就分不清
是静默生效还是引擎没工作（153 的教训）。

### 三个坑（本轮真踩到的）

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| "跟踪表为空"不是前置条件 | 首跑 A0 直接红：`tracked=11`，items 里是 `order-service:8204`、`gateway:8088` 这些现场真实 active 告警（服务容器停着，AM 一直在 firing） | 改成判「本次 tag 的两条探针还不在跟踪表里」；收集器收到的无关消息一律按 `run` 标签过滤 |
| 真实告警被我的静默连带按住 | 静默按 `application=yichen-gateway` 匹配，现场那条真实的 gateway down 也被罩住 40 秒，到期同样补喊一条 | 只是实验副作用（不按 tag 计入判定）；静默要尽量窄、跑完自然过期——154 的审计也是这个理由 |
| D1 的数字要留 `for` 的余量 | 实测 11 分钟而门槛 10 分钟：多出的 1 分钟是规则 `for`（146 把起算点还原成"故障开始"）加静默期本身 | 判据取下界「≥ startsAt 之前」；写成 `== 10` 会因 `for` 误红 |

### 实测

| 场景 | 结果 |
| --- | --- |
| 主路（`/tmp/sc155b.log`） | **8/8**：A1 那条 suppressed 且不在 items、A2 0 条而域外已到、B1 过期后立刻 1 条、D1 文案「11 分钟」、B2 不重发 |
| 首跑（`/tmp/sc155a.log`） | **6/7**：只有 A0 红（现场 11 条真实告警被当成"跟踪表不干净"），其余全绿 |
| 反证 `--blind-hold`（`/tmp/sc155blind.log`） | **3/8**：Z、A0、C1 绿；A1/A2/B1/D1/B2 红，红在真观测（那条被跟踪、已收 1 条） |
| CI（run 52467604107） | 三 job 全绿：verify 0:50、A 18:08、B **76:55**（新增第 56 步 1 分 03 秒） |

### 动到的文件

`scripts/verify-silence-defers-escalation.py`（新增，8 项）、
`docs/design/silence-merely-defers-escalation.md`（新增）、`.github/workflows/build.yml`
（新增步骤「静默把债攒着」，第 55 位，`timeout-minutes: 8`；failure annotation 日志列表补
`alert-silence-defer.log`、`yichen-silence-defer-messages.jsonl`、
`yichen-silence-defer-escalate.log`）、`docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`。

## 2026-12-29（第一百五十四轮）：静默的作用域是标签，不是告警身份

### 现象：一条只写 application 的静默，把整条服务的告警都罩住了

152 量时间维度、153 量边界，这一轮量**作用域**——一条静默到底盖住多少东西。答案不在文案里，
在 `matchers` 里。

`/tmp/exp154.log`（一条只按 `application=yichen-gateway` 匹配的 45 秒静默，注入 4 条探针）：

| t+ | gateway 下三条（service down / channel dead / queryjob paused） | payment 一条（对照） |
| --- | --- | --- |
| 15s | 三条全 `suppressed`、`silencedBy` 有值，sink 0 条 | `active`，sink 1 条 |
| 30s | 同上 | 同上 |
| 48s（到期） | 三条全回 `active` | 仍 1 条 |
| 78s | 到期后三条各补 1 条 | 仍 1 条 |

一句话：静默匹配的是**标签**，同一张标签下的不同告警是一条命。人只想静默"网关重启一下"
的噪声，顺手把"渠道死了"也静默了，而台账只看得到"一条静默、一个 matcher"。

### 八项门禁

`scripts/verify-silence-scope.py`，约 3 分钟，自起接收端（`alert-sink.py` :9099），只读 AM
的 `/api/v2/*`，建三条短命静默（宽 60 秒 / 窄 20 秒 / 打错值 100 秒），全部自然过期。

| 项 | 判据 |
| --- | --- |
| Z | 9099 空闲；被占就红并点出占用（不替你杀进程） |
| A0 | AM 就绪、sink 是我这个进程、注入前 0 条基线 |
| A1 | 宽度：同 application 下三个不同 alertname 全 `suppressed`，`silencedBy` 都指认同一条宽静默 |
| A2 | 期内全不出声：三条在窗口里 sink 0 条，而同一次注入的域外那条已进 1 条 |
| B1 | 域外不受影响：另一个 application 的同名告警 `active`、sink ≥1（尺子） |
| B2 | 到期各补一次：到期后三条各 1 条 |
| B3 | 不重发：再等 30 秒仍是各 1 条 |
| C1 | 反证：台账上还活着一条 `application` 打错后缀的静默，三条却全回 `active` |
| D1 | 审计认宽度：`--audit-only` 点名「不含 alertname 的宽静默」，含 alertname 的窄静默不点 |

### 三个坑（本轮真踩到的）

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 反证不能与宽静默同时做 | 宽静默连"准备用来证明打错值没罩住"的告警也按住了，C1 永远等不到 `active`（首跑就是这样红的） | 打错值那条建得比宽静默晚 40 秒到期，C1 移到宽静默过期后判 |
| 审计与观察抢同一个窗口 | 期初睡满整个 `silence-wait` 再审计，静默刚好过期，`wide_silences()` 只认 `active` → 首跑 D1 点名落空 | `--quiet-window` 默认 `silence-wait - 15`：观察 45 秒、审计留 15 秒 |
| 自己造的窄静默压到后面的项 | D1 的窄静默按 `alertname+instance` 盖住 a 那条、寿命与宽静默一样长，C1 判"三条全 active"时 a 仍 `suppressed` | 窄静默改 20 秒；C1 只看 b/c，a 的恢复交给 B2 的"各 1 条" |

### 实测

| 场景 | 结果 |
| --- | --- |
| 主路（`/tmp/sc154b.log`） | **8/8**：A1 三条全 suppressed 且 `silencedBy` 同一条、A2 45 秒 0 条而域外 1 条、B1 域外 active、C1 打错值那条活着却没罩住、B2 到期各 1 条、B3 不重发、D1 宽点名窄不点 |
| 反证 `--blind-hold`（`/tmp/sc154blind.log`） | **2/8**：A0、B1 绿；A1/A2/D1/C1/B2/B3 红，红在真观测（三条 `active`、窗口内各 1 条） |

### 动到的文件

`scripts/verify-silence-scope.py`（新增，8 项）、`docs/design/silence-scope-is-a-label.md`
（新增）、`.github/workflows/build.yml`（新增步骤「静默的作用域是标签」，第 54 位，
`timeout-minutes: 8`；failure annotation 日志列表补 `alert-silence-scope.log` 与
`yichen-silence-scope-sink.log`）、`docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`。

### CI 实测

run `52443653052`（`be1977a`）：verify **1 分 12 秒**、A **18 分 06 秒**、B **73 分 00 秒**
（153 是 73 分 48 秒；本轮新增一步 100 秒，替换掉的那段等待没有变）。三个 job 全绿，
第 54 步与第 55 步（chain-coverage，7 项自证串）均 success；B 的 92 分钟上限还剩 19 分钟。

## 2026-12-29（第一百五十三轮）：静默会吞掉恢复，过期补发只补「还在 firing 的」

### 现象：静默期里故障自己好了，群里什么都没收到

152 量清了"静默期不出声、到期补发一次 firing"。补发成立，是因为**故障还在**。这一轮问
另一面：如果故障在静默还没到期时自己好了，群里会收到什么？

`/tmp/exp153.log`（建 75 秒静默，30 秒时把那条标成已结束）：

| t+ | AM 里的状态 | sink（该条） |
| --- | --- | --- |
| 0s | `suppressed`、`silencedBy` 有值 | 0 |
| 30s | 仍 `suppressed` | 0 |
| 40s（已标记结束） | `absent` | 0 |
| 55s | `absent` | 0 |
| 78s（静默到期） | `absent` | 0 |
| 98s | `absent` | 0 |

`/tmp/exp153b.log`（同样的注入与自愈，**不建静默**）：12 秒 firing 进群 1 条；标记结束后
10 秒 resolved 进群 1 条；再等 60 秒仍是 1 + 1，没有重复。

两张表放一起：

> 一条被静默的故障如果在静默期内自愈，群里既没收到它出现、也永远收不到它恢复；
> 静默到期后也不补——因为 AM 里那条已经不在了，没有「未投递的恢复」这种东西。

### 为什么不对称

152 的"到期补 1 条 firing"成立，是因为到期时那条仍是 firing，AM 只是解除抑制、把还在的
状态推出去。这一轮里它已经 resolved 并从 `/api/v2/alerts` 摘掉了（A3 实测 `absent`），
补发没有对象。

所以"静默期间不出声"的代价比 152 写的更重：它不只是延后，它能把一段故障从群里的历史里
整个抹掉——那段时间群里看起来"一切正常"，恢复页也没有任何提示。

### 八项门禁

`scripts/verify-silence-swallows-recovery.py`，本机约 3 分钟，自起接收端（`alert-sink.py`
:9099），只读 AM 的 `/api/v2/*`，建一条 60 秒静默（自己会过期）。

| 项 | 判据 |
| --- | --- |
| Z | 9099 空闲；被占就红并点出占用（不替你杀进程） |
| A0 | AM 就绪、sink 是我这个进程、注入前 0 条基线 |
| A1 | 静默生效：`state=suppressed` 且 `silencedBy` 指认得 |
| A2 | 静默期自愈不出声：标记结束后在剩余窗口里 firing 0 条、resolved 0 条 |
| A3 | 静默期内 AM 里就没了：`absent`——这就是"到期补不回来"的原因 |
| B1 | 到期也不补：到期后 45 秒仍是 0/0 |
| B2 | 不延迟补：再等 30 秒还是 0/0 |
| C1 | 对照组：同样注入与自愈、不建静默 → firing 1 条 + resolved 1 条 |
| D1 | 台账不留脏的：AM 把那条静默标成 `expired`，本轮没有还挂 `active` 的静默 |

C1 是整套"0 条"的尺子：没有它，A2/B1 的 0 条分不清是静默生效，还是这种注入方式本来就
不产生通知——151 与 152 各栽过一次同类跟头。

### 实测

| 场景 | 结果 |
| --- | --- |
| 主路（`/tmp/rec153b.log`） | **8/8**：A2 48 秒窗口 0/0、A3 `absent`、B1 45 秒 0/0、B2 30 秒仍 0/0、C1 对照组 1/1、D1 `expired` 且台账干净、收尾探针标结束 |
| 反证 `--blind-hold`（`/tmp/rec153blind.log`） | **3/8**：A0/C1/D1 绿；A1/A2/A3/B1/B2 红，且红在真观测（A 条 `active`、窗口内先收到 firing） |

### 动到的文件

`scripts/verify-silence-swallows-recovery.py`（新增，8 项）、
`docs/design/silence-swallows-the-recovery.md`（新增）、`.github/workflows/build.yml`
（新增步骤「静默期里故障自己好了，那条恢复会不会来」，第 53 位，`timeout-minutes: 8`；
failure annotation 日志列表补 `alert-silence-recovery.log` 与
`yichen-silence-recovery-sink.log`）、`docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`。

### CI 实测

run `52420498989`（`52ace28`）：verify **0 分 48 秒**、A **17 分 18 秒**、B **73 分 48 秒**
（152 是 71 分 00 秒，本轮新增一步 175 秒）。三个 job 全绿，第 53 步与第 54 步
（chain-coverage，7 项自证串）均 success；B 的 92 分钟上限还剩 18 分钟。

## 2026-12-28（第一百五十二轮）：静默是人的豁免，也得有期限

### 现象：最后一个开关，从来没被看过

151 把"配置里写的豁免"（`chain-coverage.yml` 的 `unscraped`）变成了"要有实测证据"。静默是
同一个东西的另一半——它不写在文件里，写在 Alertmanager 的运行时状态里：一条 `matcher` 命中的
silence，会让告警**照样 firing、`/api/v2/alerts` 里照样查得到**，只是不再往群里发。

于是本仓库反复用的一条判据在这里给出相反的答案：

> 「AM 里查得到这条告警」≠「群里收得到这条告警」

132 的 B3、151 的 B1 都用前者证明"告警进了 AM"——那是对的；换成静默场景，同一个判据会读成
"链路正常"，而那一页永远不会出现。

`/tmp/exp152.log`（注入两条同构探针，给 A 建 90 秒静默，B 的 matcher 多打一个后缀）：

| t+ | A（被静默） | B（matcher 打错） |
| --- | --- | --- |
| 0s | `state=suppressed`、`silencedBy=[f5347e09…]`、sink 0 条 | `state=active`、sink 0 条 |
| 10s | 同上，sink 仍 0 条 | `active`、**sink 1 条**（已经进群） |
| 90s | 静默到期 → `active`、`silencedBy=[]`、sink 仍 0 条 | 1 条 |
| 100s | `active`、**sink 1 条**（补发） | 1 条 |
| 210s | 1 条（没有狂补） | 1 条 |

三件事：静默期间是真不出声（不是降级投递）；到期会补发一次（**静默不是 resolve**）；
matcher 打错一个字符就完全没生效，而台账上写着"已静默"。

### 八项门禁

`scripts/verify-alert-silence.py`，约 3 分 20 秒，自己起一个接收端（`alert-sink.py` :9099），
只读 AM 的 `/api/v2/*`，不改配置。

| 项 | 判据 |
| --- | --- |
| Z | 9099 空闲，被占就红并点出 pid（137：脚本不替你杀进程） |
| A0 | AM 就绪、sink 是我这个进程、注入前 0 条基线 |
| A1 | 建 75 秒静默 → 那条 `state=suppressed` 且 `silencedBy` 指认得 |
| A2 | 75 秒里 sink 收到该条 **0** 次 |
| B1 | 到期 60 秒内补到 1 次，`state` 回 `active`、`silencedBy` 清空 |
| B2 | 再等 30 秒仍是 1 次 |
| C1 | matcher 打错一个后缀的静默 → 那条一直 `active`、静默期内就进了 sink |
| D1 | 期限审计：真实台账无超限；造一条超限的能点名；到期 AM 自己标 `expired`、审计自动干净 |

`--audit-only` 只跑 D1（秒级），可单独挂巡检。

### 三个坑（这一轮真踩到的）

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 假反证 | `--blind-hold` 第一版是"静默照建、把 `sid` 置 None"。跑出 4/8 看着挺好，但红的是 `sid is None` 那个记账分支。旁路观测（`/tmp/sildbg2.log`）显示反证模式下 A 条 `state` 一直是 `suppressed`，落盘到静默到期（+45 秒）才出现 | 反证**根本不调** `silence()`；A1/A2/B1 的失败理由改成打印真实观测（`state=active`、sink 1 条）。与 151 的"反证不许提前 return"同类：反证也要真的制造那个条件 |
| instance 复用撞组 | 探针 instance 写死 `silence-a:8200`，上一轮探针 `endsAt` 还在 15 分钟内，新告警落进同一个组，首推要等 `group_interval` 30 秒，A2 的 0 条可能只是"还没到推的时候" | instance 编上本轮记号（`<tag>-a:8200`），永远是新组，首推走 `group_wait: 10s`。129 的 storm 脚本记过同一个坑 |
| 端口通不等于我的进程 | `start_sink()` 只探 9099 通不通；上一轮 sink 还坐着时，本次进程绑定失败秒退，探测却成功——写盘写到别人的文件，后面所有"收到几条"都读成 0 | 探测后再确认 `proc.poll() is None`；自己那个退了就说明坐上去的是别人（140：先问这是谁的） |

### 实测

| 场景 | 结果 |
| --- | --- |
| 主路（`/tmp/sil152g.log`） | **8/8**：A1 `suppressed`+`silencedBy`、A2 75 秒 0 条、C1 打错的没罩住、B1 到期补 1 条、B2 仍 1 条、D1 点名+自动过期 |
| 反证 `--blind-hold`（`/tmp/sildbg3.log`） | **4/8**：A1/A2/B1/B2 红，且红在真观测（A 条 `active`、+15 秒落盘 1 条）；A0/C1/D1 绿，项数恒为 8 |
| 收尾 | 跑完把注入的探针标成已结束，AM 里 0 条残留（不收的话它们会陪着后面每一步） |

### 动到的文件

`scripts/verify-alert-silence.py`（新增，8 项）、`docs/design/silence-is-an-exemption-too.md`
（新增）、`.github/workflows/build.yml`（新增步骤「静默能不能把人一起静默掉」，第 52 位，
`timeout-minutes: 8`；failure annotation 日志列表补 `alert-silence.log` 与
`yichen-silence-sink.log`）、`docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`。

### CI 实测

run `52265307739`（`5e421d3`）：verify **1 分 06 秒**、A **17 分 54 秒**、
B **71 分 00 秒**（151 是 68 分 06 秒~68 分 19 秒，本轮新增一步约 2 分 31 秒：
第 52 步 151 秒，`timeout-minutes: 8` 余量充足，B 的 92 分钟上限还差 21 分钟）。
三个 job 全绿，第 52 步与第 53 步（chain-coverage，7 项自证串）均 success——
151 的"改项数要连门禁一起改"这次一次到位。

## 2026-12-27（第一百五十一轮）：被豁免的那一跳，有没有证据

### 现象：AM 是唯一一个"有人解释、没人验过"的环节

`chain-coverage.yml` 里 `alertmanager` 一直挂在 `unscraped`，理由是"这一层由 132 的
guard 覆盖（它绕开 AM 直接推群），不重复设规则"。理由是对的，但它是**论证**不是**证据**：
132 的脚本只验了 guard 自己被杀会被规则喊，以及 **pause Prometheus**（走"校准源过期、
判据失去判别力"那条分支）。**AM 被 pause 从来没测过**——那走的是另一条分支：Prometheus
活着、校准活着，只是心跳不来了，判据靠 `gap > 120` 往前推。

### 本机实证（`/tmp/exp151.log`，pause 200 秒）

| t+（相对 pause） | guard | gap | 群里 |
| --- | --- | --- | --- |
| 0 | ok | 45.3 | 4 条（历史） |
| 60 秒 | ok | 105.4 | 4 |
| **80 秒** | **alarm** | 125.4 | **5**（「告警链路心跳断了——这条不经过 Alertmanager」） |
| 200 秒 | alarm | 245.7 | 5（不刷屏） |
| unpause+60 秒 | ok | 80.9 | 8（恢复 + AM 把暂停期间积压的补发出来） |

盲窗 = 阈值 120 秒 − pause 那一刻心跳已有的滞后（36~64 秒），实测 **51~84 秒**。

### 落地

- `deploy/prometheus/chain-coverage.yml`：`unscraped` 条目新增 `evidence:`
- `scripts/verify-chain-coverage.py`：新增 **B3**（脚本在、脚本里真有那一项、证据带数字）
- `scripts/verify-am-blind.py`（新，六项，约 7 分钟）+ `--blind-hold`
- 设计文档 `docs/design/am-exemption-has-evidence.md`
- CI 新增一步「AM 自己哑了谁去喊人（真 pause 一次 · 豁免要有证据）」`timeout-minutes: 12`
- `integration-ops` 的 `timeout-minutes` 80 → **92**（前三轮加了约 12 分钟，余量只剩 17）

### 这一轮改掉的三处自己写错的东西

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 用"灌一条探针看恢复后补发"验不漏发 | 实跑红：探针在 pause 前已进群 2 次，恢复后 90 秒没有第 3 次。三个原因同时干扰——适配器 300 秒去重窗口、AM `resolve_timeout: 1m`（暂停超 1 分钟它已被判过期）、`group_interval` 批次合并 | 换成 Prometheus 自己的两本账：暂停期间 `notifications_errors_total` 涨（在重试）、恢复后 `sent_total` 继续涨。与去重/过期/合并全都无关 |
| `--blind-hold` 在 C1 处提前 `return` | 反证只打了 5 项，比主路少一项——看的人会以为"少的那一项是通过的" | 反证也把流程走完，D1 照样判红，项数恒为 6 |
| `unscraped` 段复用了解析 `exempt` 的 `job` 游标 | 最后一个 process 名会被 `flush()` 写进 `reasons`，B2 的白名单凭空多一条 | 用独立游标 `cur` |

### 实测

| 场景 | 结果 |
| --- | --- |
| 主路（第三次跑） | **6/6**：A0 gap 36.2 / A1 75 秒不喊 / B1 pause 后 **84 秒**喊 / B2 只 1 条 / C1 恢复 / D1 投递失败涨 **15**、恢复后 sent 3678→3698 |
| `--blind-hold` | **2/6**：A0/A1 绿，B1/B2/C1/D1 四项红（不制造断链就什么都证明不了） |
| B3 反向证明 | 把 `evidence:` 注释掉 → B3 红（5/6）；恢复 → 6/6 |
| 前两次主路 | 5/6、5/6，都是 D1 红在探针方案上——这两个红是这一轮真正改设计的动因 |

### CI 实测（run `52092923372`，全绿）

| job | 结果 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8/8 | 1 分 06 秒 |
| 集成验证 A · 业务链路 | 44/44 | 17 分 52 秒 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 65/65 | **68 分 19 秒** |
| 整轮 | success | 约 68 分 |

这一步自己在流水线里 **3 分 50 秒**（本地主路要 6 分钟：CI 上 pause 那一刻的心跳滞后更小，
出声更快，B2/C1/D1 的等待也走得更顺）。B 从 62~64 分涨到 68 分——151 的 3 分 50 秒
加上前置清理的 3 秒，`timeout-minutes: 92` 的余量还剩 24 分钟。

同一次 run 里 150 那一步 6 分 23 秒、140 的停 Prometheus 4 分 12 秒，仍是 B 里最长的两步。

### 流水线里的坑：9101 上坐着上一步的哨兵

首跑 CI `52075261949` 在这一步开局就红：

```
[FAIL] Z 端口 9101 被占用 — guard 需要它空闲。按 137 的规矩脚本不替你杀进程，自己看清楚是谁占的
```

占它的是**往前第七步**「guard 自己挂了谁去喊人」故意留守的 guard——那一步跑完不关守卫，
为的是不让 `up{job="watchdog-guard"}` 变 0、凭空多一条假告警，pid 写在
`/tmp/yichen-guard-liveness.pid`。本地手跑时 9101 本来空着，看不出来。

修法沿用同一套约定，只认 pid 文件、不 pkill 也不按端口猜：

- 起自己的 guard 前，若 `/tmp/yichen-guard-liveness.pid` 在，`kill -9` 它写下的那个 pid 并删文件；
- 自己跑完再把守卫**重新留守**回 9101（`nohup` 起一个、pid 写回同一个文件），否则后面每一步
  都要在一条假告警上做基线——这等于把坑原样传给下一个步骤。

顺带记一条踩到的写法陷阱：`cd repo && nohup … &` 的 `$!` 是**外层复合命令的子 shell**，
不是 python 的 pid，按它写文件再 kill 只会杀掉子 shell、端口照样占着。`nohup … &` 要单独成行。

同一轮还暴露了**第二处漏改**：第 52 步绿了以后，紧挨着的「链路上每一跳都要有人看」红了。
可它自己的日志是 **7 / 7 通过、`CHECKS=7 PASS=7`**——红的是流水线里那行自证串，
还写着 `CHECKS=6 PASS=6`（151 给这一项加了 B3，项数 6 → 7，脚本改了、门禁忘了改）。
首跑时前一步先红、这一步根本没跑到，所以这条漏改藏了一轮才露出来。

两处是同一个毛病：**改项数时要连门禁一起改**。`grep` 在整个 workflow 里只有两处硬编码项数
（这一步的 `CHECKS=7`、151 那一步的 `[0-9]+ / 6`），其余步骤没有自证串——加项时顺手扫一遍这两处。

## 2026-12-27（第一百五十轮）：账本自己哑了，谁去喊人

### 现象：告警原文的账本不在任何人的账上

`alert-sink.py`（`:9099`）是 catch-all 路由 `local-sink` 的落点，群里消息会被刷掉、
账本不会——它是事后追溯的唯一出处。可它一直没人看：`prometheus.yml` 不抓它、
`rules.yml` 没有一条规则看它，136 的 `chain-coverage.yml` 把它写在 `unscraped` 里，
理由是"它死了还能靠群消息看见故障本身"。

这条理由把两件事混了：群里看得见的是**故障**，看不见的是**账本死了**。
恰恰因为它一死群里一切正常，所以才没人会注意。

### 落地

- `scripts/alert-sink.py`：暴露 `/metrics`（`requests` / `records` / `writeErrors` /
  `fileBytes` 四个数），写盘失败改成回 **500**（原来是 200，AM 会认为投递成功、连重试都不做）
- `deploy/prometheus/prometheus.yml`：新增 `alert-sink` job（第 6 个抓取目标）
- `deploy/prometheus/rules.yml`：新增组 `yichen-alert-sink`，两条规则
  `YichenAlertSinkDown`（`up==0`）与 `YichenAlertSinkStale`（收到请求但零记录）；
  第三条 `YichenAlertSinkWriteFailing` 是 CI 首跑红了之后补的（见下）
- `deploy/prometheus/rules_test.yml`：3 组新用例（第 34/35 组 + 静默期、正常期两个反例）
- `deploy/prometheus/chain-coverage.yml`：把 sink 从 `unscraped` 摘掉（豁免理由被推翻）
- `scripts/verify-chain-coverage.py`：`EXPECT_JOBS` 5 → 6
- `scripts/verify-alert-sink-liveness.py`（新，八项，约 9 分钟）
- 设计文档 `docs/design/sink-watched-by-numbers.md`
- CI 新增一步「账本自己哑了谁去喊人（真停一次 · 能收不能写）」

### 关键判断：`up == 0` 不够

sink 只在启动时试写一次盘，之后就假设路径一直可写。`/tmp` 被清、磁盘满、目录权限变
之后：进程还在、端口还在回 200（现在改 500 了）、`up` 一直是 1，账本却从某一刻起是空的。
所以第二条规则的判据是"**收到过请求，却一行没记下**"：

```
increase(yichen_alert_sink_requests_total[10m]) > 0
  and increase(yichen_alert_sink_records_total[10m]) == 0
```

不能用"最后一条记录太旧"：没有告警的夜里账本本来就该是空的，那样会天天误报。

### 实测踩的五个坑（都是"判据看得见假象"）

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| **Prometheus 自己写不进 WAL** | Docker 虚拟盘满（`/dev/vda1 100%`），所有规则 `health=err`、`write to WAL: no space left on device`。规则照常 firing，但 `ALERTS` 序列空 → 所有"等 firing"的判据读成"没响"，`not firing` 反向写法恒真 → **整套静默假绿** | 加 **A1.5**：先验所有规则 `lastError` 为空；环境侧 `docker builder prune -f` 腾 11.1G 后重启 Prometheus |
| AM 的排队通知污染"计数从零" | D1 起全新 sink 后断言 `records==0`，实测 `1/1`——C1 的 resolved 通知正好落在新 sink 上 | 改取基线比增量（Δrequests / Δrecords / ΔwriteErrors） |
| Stale 是 10 分钟窗口 | A0/B1 的成功记录还在窗口里（counter reset 会被 `increase` 并入），端到端要等 10 分钟 | 分层：D1 验指标账，规则账交 promtool 用例 |
| 只改目录权限不够 | sink 启动时已 `open(...,"a")` 建出文件，目录 500 不影响往已有文件里写 | 文件 400 + 目录 500 一起改 |
| `terminate()` 不等于端口腾出来 | 旧 sink 仍占 9099，新 sink bind 失败退出，`/metrics` 读到旧进程计数 | `stop_sink()`：terminate → wait → kill → 轮询端口真空出来 |

### 实测

| 场景 | 结果 |
| --- | --- |
| 主路 | **8/8**：A0/A1/A1.5/A2/B1/B2/C1/D1 全绿；D1 打"3 条全 500、Δrequests=3 而 Δrecords=0、ΔwriteErrors=3；权限还回去后又记账" |
| `--blind-write` | **7/8，只 D1 红**（不改只读 → 3 条全 200、Δrecords=3） |

### CI 首跑红了：新指标在审计脚本眼里不存在（第 25 步）

推送后 `integration-ops` 在第 25 步「指标覆盖审计」失败，第 51 步因此 skipped。
本地复跑同一条命令，红在 D 项：

```
✗ D 规则引用了不存在的指标名：yichen_alert_sink_records_total, yichen_alert_sink_requests_total
```

`verify-metric-coverage.py` 只扫 Java 源码里的指标声明；脚本自己现写 `/metrics` 的
（`alert-forward.py`、`watchdog-guard.py`、`alert-escalate.py`）必须登记在
`deploy/prometheus/metric-coverage.yml` 的 `declared_extra`。150 给 sink 加了 4 个指标
却漏了这一步——**这正是这条审计存在的意义**：新指标一出现，要么有规则、要么有理由。

补法分两层：

- `declared_extra` 登记 sink 的 4 个指标（静态扫描才看得见它们）
- 规则层补一条 `YichenAlertSinkWriteFailing`：`increase(yichen_alert_sink_write_errors_total[10m]) > 0`、
  `for: 1m`。它比 `Stale` 早一步——`Stale` 要等"有请求却一条没记下"（窗口 10 分钟 + for 2 分钟），
  这条在**第一次写失败**就响；写坏但偶尔又写成功时，只有它会响
- `file_bytes` 进白名单：它是排查用的旁证，没有可判的绝对阈值（空账本由 `Stale` 抓、
  写失败由 `WriteFailing` 抓）
- `rules_test.yml` 补第 36 组（写失败 → firing；counter 恒 0 → 不响）与第 37 组
  （写坏过、之后不再涨 → 2 分钟在响，15 分钟窗口滚过不再响），用例块 38 → **41**；
  规则 27 → **28** 条
- `verify-alert-sink-liveness.py` 的 D1 顺带端到端验新规则：写失败后等 `firing` → AM →
  群（`--blind-write` 时跳过等待，写成功了本来就不该响，D1 因此也红在这一点上）

一个坑：`increase()` 不聚合，series 标签（`job`/`instance`/`env`）会原样带上来。
promtool 用例的 `exp_labels` 少了这三个标签，第一次跑 E1 直接失败——`Stale` 用 `sum()`
聚合掉了标签，照它的写法抄会错。

补完之后本地复跑：主路 **8/8**（D1 打"…；`YichenAlertSinkWriteFailing` 进 firing、
AM 1 条、群里 2 条"）、`--blind-write` **7/8 只 D1 红**、`verify-metric-coverage.py`
全部通过（声明 42 个 / 规则引用 17 个 / 白名单 26 个）、`verify-alert-rule-test-coverage.py`
5 项全过（41 组用例 promtool SUCCESS）。

### CI 验收（run `52044170744`，`509564f`）

首跑 `52038028882`（`6699fda`）在 `integration-ops` 第 25 步「指标覆盖审计」失败，
第 51 步因此 skipped——不是这一步的问题，是它前面那道审计先把它挡下了。

| 项 | 结果 |
| --- | --- |
| 整轮 | **全绿 64:57**（`02:25:37Z → 03:30:34Z`） |
| 三 job | verify **1:06** / A **16:56** / B **63:26** |
| 第 51 步（本轮新增） | **382 秒**（6:22；`timeout-minutes: 14`，本机 11 分钟里的一半是 A2 等旧账、B1 反证 150 秒） |
| 第 50 步（escalator-liveness） | 198 秒（149 那次 183 秒） |
| 第 49 步（escalation） | 218 秒 |
| 第 25 步（指标覆盖审计） | 秒级，修完后正常通过 |

比 149 的 59:04 长了约 6 分钟：新步骤 6:22，剩下的抖动在 A 少 1.5 分钟、B 多 1 分钟。
两条渠道都验到了——D1 里 `WriteFailing` 进 firing、AM 1 条、群里 2 条（飞书 + 钉钉各一）。

### 回写耗时那一轮又红了：`integration-ops` 第 29 步（3 秒）

`b90e052` 只改 CHANGELOG，run `52051233406` 却在第 29 步「群机器人适配器」失败：

| 项 | 事实 |
| --- | --- |
| 位置 | 第 29 步，`03:56:13Z → 03:56:16Z`，**3 秒**（`timeout-minutes: 2`，不是超时） |
| 后果 | 第 30 步起全部 skipped，B job 03:56:33 结束 |
| 日志 | 匿名 API 取不到 step 日志（`/logs` 要认证），annotation 里只贴到 `alertmanager.log` |
| 本地 | 同一条命令 `python3 scripts/verify-alert-forward.py` **15/15 绿** |

不猜根因：拿不到日志就是拿不到。这条红暴露的是另一件事——**这一步红了说不清为什么**。
原来的 `A 适配器就绪` 只判 `forward.poll() is not None`，失败文案是"9100 上的适配器起不来
（端口被占？）"：占的是哪个端口、谁占的、适配器自己退出的原因，全丢在 `stderr=DEVNULL` 里。

改四处，让它下次红的时候自己把话说完：

| 改动 | 作用 |
| --- | --- |
| `A0 端口预检` | 开工先 bind 一遍 7 个端口（9100~9104、9200、9202）；被占就红，并用 `lsof`/`ss` 打出 pid 与命令行 |
| `A 适配器就绪` | 不只看进程活着，还要 `GET /` 真能答话；失败时打出退出码与日志尾部 |
| 适配器日志 | `stdout/stderr` 从 `DEVNULL` 改到 `/tmp/verify-forward-<port>.log`，失败读尾部 8 行 |
| 兜底清理 | `atexit` + `SIGTERM`/`SIGINT` → `cleanup_children()`：被 CI 超时就地打断也不留孤儿适配器占着 9100 |

顺手修了一处**过严**的判据：`H dry-run` 原来的条件是"机器人一条新增都没有"
（`len(bot_hits) == before`）。前面某一项的投递晚到就会把它判红——本地实测踩到过一次
（新增 1 条，但不含 dry-run 探针）。干跑承诺的是"这次请求不投递"，不是"这一秒整台机器
都安静"，改成只认"探针有没有被投出去"。

反证与实测：

| 场景 | 结果 |
| --- | --- |
| 正常 | **16/16**（新增 A0），日志 `[INFO]` → `[PASS] A0 端口预检 — … 都空闲` |
| 反证：先 `python3 -m http.server 9100` 占住端口 | **0/1**，`A0` 红并打出 `:9100 被 python3.1 69986 rock … TCP 127.0.0.1:9100 (LISTEN) 占着` |
| 反证：跑到 1 秒时 `kill -TERM` | `9100` / `9102` 都空，**不留孤儿** |
| 两次连跑 | 16/16 稳定 |
### 第 58 步也红了：同一个毛病，第二次

29 步修完（`2d28d0e`），run `52054327447`（`9ebe952`）第 29 步和第 51 步都 success，
第 58 步「停服务到群里看到要多久」却 failure：

| 项 | 事实 |
| --- | --- |
| 位置 | 第 58 步（`timeout-minutes: 8`），之后 B job 结束、job 级 failed |
| 日志 | 第 53 步贴的 annotation 只有 `alertmanager.log`——**脚本自己的输出在 `/tmp/logs/alert-latency-budget.log`，而它不在第 53 步那张手工清单里** |
| 本地 | 这一项需要业务容器在跑（`yichen-cloud-user-service-1`），本机当前只起了 prometheus/alertmanager/zipkin，复现不了 |

两次红（29 步、58 步）是同一个毛病：**步骤红了，但它的话没人听得见**。修法也同构：

| 改动 | 作用 |
| --- | --- |
| `verify-alert-latency-budget.py` 加 `port_free` / `who_holds` / `tail_of` | 起接收端之前先 bind 一遍 `:9099`：被占就红，并打出占用者 pid 与命令行，明说"上一环没清场，不是本项的问题" |
| 同上，把预检放在 `up=1` 之前 | 端口是常量条件、`up` 是运行条件，先清场再验目标 |
| 同上，A0 起不来时贴日志尾部 | 原来只说"见 /tmp/latency-sink.log"，那份文件在 CI 里同一份 artifact 才有；现在直接把尾部 8 行打进输出 |
| `.github/workflows/build.yml` 在 B job 末尾加「红了就把最后写的那份日志贴出来」（`if: failure()`） | 不管失败的是哪一步，把 `/tmp/logs` 下**最后写过的那份**日志尾部 40 行贴成 annotation |

为什么怀疑 `:9099`：同一条链上好几步都往 9099 起接收端（第 51 步账本自检、第 52 步 up 覆盖审计的
"真 kill 一次"），第 58 步的 A0 只等 5 秒，bind 失败就是一句"接收端没起来"。第 56 步的接收端轮转
用的是 9330 起，不冲突。这是推测，**没拿到第 58 步那次失败的日志，就不写"根因是什么"**——
所以先补的是"下次红了能看见自己的输出"和"端口被占时别再冒充组件故障"这两件事。

反证与实测：

| 场景 | 结果 |
| --- | --- |
| 先 `python3 -m http.server 9099` 占住 | **前置不满足**：`[FAIL] A0 接收端端口 :9099 已被占用` + `占着的是：python3.1 18662 rock … TCP 127.0.0.1:9099 (LISTEN)` + "上一环没清场" |
| 端口空闲（本机 user-service 没跑） | 照旧走到 `[FAIL] A0 目标不是 up=1，先把它跑起来再测`——预检不误伤 |
| 清理后 | `9099` 空，无残留 |

### CI 验收（run `52062460456`，`8286892`）

两处改动落地后重跑，**全绿**：

| 项 | 数据 |
| --- | --- |
| 整轮 | **63.4 分**（`05:24:42Z → 06:28:04Z`） |
| 三 job | verify **0.9 分** / A **18.4 分** / B **62.3 分** |
| 第 29 步 群机器人适配器 | success（A0 端口预检 + 兜底清理上一轮引入） |
| 第 51 步 账本自己哑了 | success **368 秒** |
| 第 52 步 up 覆盖审计 | success **88 秒** |
| 第 58 步 停服务到群里看到要多久 | **success 125 秒**——同一份代码上一轮红、这一轮绿，说明它是偶发而不是必红 |
| 第 59 步（新增）红了就把最后写的那份日志贴出来 | skipped（本轮没红，符合 `if: failure()`） |

第 58 步 125 秒是它正常的水位（上一轮 `52044170744` 里它是 118 秒）。红的那次没留下日志，
所以"红的时候到底卡在哪"仍然未知；这一轮补的是**下次红时能看见**，不是这次红的根因。

## 2026-12-26（第一百四十九轮）：升级进程自己挂了，谁去喊人

### 现象：链条最后一跳没人看

135~148 把 `alert-escalate.py` 做成了"没人管就再喊一声"的角色，可它自己一死，
`Prometheus → AM → escalate → 群` 就断在最后一跳。`E1` 只验了规则
`YichenAlertEscalatorDown` **在**、带 `bot="true"`——静态的"它应该响"。
规则写了不等于测过（131），这一轮验它**真响**。

### 落地

- 新脚本 `scripts/verify-alert-escalator-liveness.py`（六项，约 6 分钟）
- CI 新增一步「升级进程自己挂了谁去喊人（真 kill 一次 · 起来就不响）」，`timeout-minutes: 14`
- 设计文档 `docs/design/escalator-watched-by-prometheus.md`

### 这一轮踩的三个坑（都是"判据不干净"）

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 9103 平时没人跑，规则**此刻已在响** | 本机开工实测 `up=0`、ALERTS 1 条、AM 1 条 active | 补 **A2**：起进程 → 等 for 过去 → 等它自己 resolved，后面的"响"才是这次 kill 造成的 |
| `ALERTS{alertname}` 在 **pending** 也算一条 | kill 后 10 秒就数到 1，判成"响了"；实际 60 秒才 firing、**70 秒**才进 AM | 判据带 `alertstate="firing"`，等待窗口按 70 秒给 |
| A2 的 **resolved 通知会排队** | 基线立刻取，群里晚到的"恢复"消息（文案同样带「没人升级了」）把 B1 判红 | 取基线前先等群里静默 30 秒 |

### 实测

| 场景 | 结果 |
| --- | --- |
| 主路 | **6/6**：`up` 变 0 → ALERTS firing → AM 1 条 → 群里真收到 2 条 |
| `--blind-kill` | **5/6，只 B2 红** |

### CI 验收（run `51961856658`，`d3d0df2`）

| 项 | 结果 |
| --- | --- |
| 整轮 | **全绿 59:04**（`14:33:45Z → 15:32:49Z`） |
| 三 job | verify **1:05** / A **18:21** / B **57:42** |
| 第 50 步（本轮新增） | **183 秒**（本机 6 分钟；`timeout-minutes: 14` 余量充足） |
| 第 49 步（escalation） | 223 秒（148 那次 222 秒，稳定） |

比 148 的 B 53:42 长了约 4 分钟，正好是新步骤的 3 分钟 + 少量抖动。

## 2026-12-26（第一百四十八轮）：升级记账要跨重启

### 现象：进程一重启，喊过的又被喊一遍

147 的"每级各喊一次"只活在 `TRACKED` 这个字典里。进程一重启字典就空了，AM 里那批
还 active 的告警重新进来，`level` 从 0 爬。本机实测（`--after 5 --after2 20 --dry-run`）：

| 阶段 | 日志 |
| --- | --- |
| 第一进程（5 秒一级、20 秒二级） | 2 声 |
| kill 掉再起，同一份载荷 | 27 秒时又喊一声**二级** |

第二次只喊二级是因为 `age` 已经 27 秒 > `--after2`；`age` 落在 5~20 秒之间时两级都会重喊。

### 落地

- 跟踪表的键从 `fp` 改成 `fp@startsAt`：同一 fingerprint 恢复后又响是**新的一次故障**，
  不许继承旧级数（顺带修了"要等 `--idle-clear` 清账才能升级下一次故障"这个旧洞）
- `--state-file`：原子写（`.tmp` + `os.replace`），只存 `level > 0`，启动先读、轮询前读
- `--state-ttl`（默认 86400 秒）：文件太老整份不读
- `--blind-state`：反证，不读不写
- 读不出来/写失败一律记 `stateErr` 继续升级——账是"少喊"用的，不是判据；方向是
  **读不出来就多喊，不会少喊**（与 145 的钟差取上界同一取舍）
- 新指标 `state_restored` / `state_entries`；`/status` 加 5 个 state 字段
- 设计文档 `docs/design/escalate-remembers-across-restarts.md`

**不走"用 AM 标签反推"这条路**：`--to` 是 `9100`（群适配器），升级载荷不经 AM，
AM 里根本不会有带 `escalated` 标签的告警。要走那条得改这条链路的形状，不只是这个脚本。

### 实测

| 场景 | 结果 |
| --- | --- |
| 三次起实例（W1 喊 2 声 → W2 重启 → W3 `--blind-state`） | W1 2 声、W2 读回 20 条账且这条仍第 2 级、**0 声**、W3 又喊 1 声 |
| 主路 `verify-alert-escalation.py` | **13/13** |
| 反证 `--blind-state` | **12/13，只 D5 红**（第二波 1 声、恢复 0 条） |

### CI 验收（run `51948821853` 全绿 55:03）

| job | 结论 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | success | 1:05 |
| 集成验证 A · 业务链路 | success | 18:03 |
| 集成验证 B · 调度 · 告警 · 故障注入 | success | 53:42 |

第 49 步（escalation，13 项含 D5）**222 秒**，比 147 的 158 秒多 64 秒——D5 要连起
三次实例（W1 喊两级、W2 读账静默、W3 `--blind-state` 重喊）。D5 在 CI 里第一次真跑就绿。

## 2026-12-26（第一百四十七轮）：喊了一次还是没人管，就再喊一声

### 现象：一条告警这一生只会被喊一声

135 把"没人管"变成动作，B2 又要求"同一个 fingerprint 只升级一次"。两条合起来：
一条告警被升级过一次之后，`alert-escalate.py` 就不再管它。那一声如果也落在没人看的
地方（半夜、群消息几十条、他正在开车），后面再没有任何动作——告警还 active，
`ageSeconds` 一直涨，群里再没有新东西。

AM 的 `repeat_interval: 1h` 兜不住这件事：它重复的是**同一页**，同一批人、同一个标题。
第一页被淹的地方，第二页会以同样的方式被淹。

### 落地

- `next_level(age)` → 0/1/2：`--after` 第一级、`--after2` 第二级；
  `want <= level` 跳过，**每级各喊一次**，不是每级每轮喊
- 第二级是另一句话：summary 前缀 `【二次升级】`、标签 `escalated="2"`、
  日志动词「二次升级」（第一级仍是 `【升级】` / `true` / 「已升级」，下游不用改）
- 记账多 `level`（只升不降）、`level2`、`escalatedAge`；恢复清账整条删，再响从第 0 级重来
- 新指标 `yichen_alert_escalation_level2_total`、`yichen_alert_escalation_max_level`；
  `/status` 每项 +`level`/`level2At`/`escalatedAgeSeconds`，顶层 +`after2Seconds`/`blindLevel2`/`sent2`
- 参数 `--after2`（默认 0 = 不设，行为与 135 完全一致）、`--blind-level2`（反证）
- 设计文档 `docs/design/escalate-has-a-second-level.md`

### 实测

| 场景 | 结果 |
| --- | --- |
| 门槛 5 秒 / 20 秒，配两级 | 5.2 秒喊「该升级」、20.0 秒喊「该二次升级」，`level=2` |
| 同参数 + `--blind-level2` | 30 秒时 `level=1`、`level2At` 空、日志 0 条「二次升级」 |
| 主路 `verify-alert-escalation.py` | **12/12**，D4 打"配了两级时 20.3 秒喊到第 2 级" |
| 反证 `--blind-level2` | **11/12，只 D4 红** |

### CI 验收（run `51942517080` 全绿 56:25）

| job | 结论 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | success | 1:04 |
| 集成验证 A · 业务链路 | success | 18:19 |
| 集成验证 B · 调度 · 告警 · 故障注入 | success | 51:17 |

第 49 步（escalation，12 项含 D4）**158 秒**，比 146 的 114 秒多 44 秒——D4 要在
`:9105` 上连着起两个实例，P 侧还得真等到 20 秒门槛。D4 在 CI 里第一次真跑就绿。

### 这一轮自己踩的坑

`--blind-level2` 第一次跑出来是 **12/12 全绿**——反证没红，等于这轮新加的那一项
根本没被验证。两处叠在一起：判据只写了 `lp_item`（"跟踪到了"就为真，P 停在一级也过），
日志用 `append` 打开所以上一轮的「二次升级」还躺在文件里。改成必须 `level == 2`
且 `level2At` 有值、并在起实例前删日志，才红成 11/12。写进 TESTING 章节了。

## 2026-12-26（第一百四十六轮）：起算点是"故障开始"，不是"for 满足"

### 现象：`startsAt` 不是故障发生的时刻

145 校准了 `age = now - startsAt` 里的钟差。这一轮量的是同一个减法里的**另一个词**：
`startsAt` 到底是什么时刻。

Prometheus 的 `/api/v1/alerts` 给 `activeAt`，AM 的 `/api/v2/alerts` 给 `startsAt`。
本机 11 条逐条对表：

| alertname | 规则 `for` | `startsAt − activeAt` | 差 − for |
| --- | --- | --- | --- |
| YichenAlertForwardDown | 60s | **60.00** | −0.00 |
| YichenServiceDown（7 台） | 60s | **60.00** | −0.00 |
| YichenAlertEscalatorDown | 60s | **60.00** | −0.00 |
| YichenWatchdogGuardDown | 60s | **60.00** | −0.00 |
| YichenWatchdog（心跳，对照组） | 0s | **−0.00** | −0.00 |

差值不是抖动，是**精确等于规则的 `for`**：`startsAt = activeAt + for`。
`for: 0` 的心跳这一对是零，正好证明差值不是 AM、也不是时钟造成的。

### 为什么这是升级链路的病

`alert-escalate.py` 减的是 `startsAt`，所以它算出来的每一秒都少了一整段 `for`：

| 规则的 `for` | 真实已经发生 | 判据看到 | 偏差 |
| --- | --- | --- | --- |
| 1m（本仓现状） | 5 分钟 | 4 分钟 | 少 1 分钟 |
| 10m | 5 分钟 | **还没到 for，根本不发** | 少 10 分钟 |
| 30m | 40 分钟 | 10 分钟 | 少 30 分钟 |

方向是"更晚才喊人"——145 刚论证过这个方向不能有，而它的量级是钟差的一千倍
（钟差毫秒、`for` 分钟）。

### 判据：把 `for` 加回起算点

- 后台线程读 `/api/v1/rules?type=alert`，按 `alertname` 建 `for` 秒数表，`--rules-interval`（60 秒）刷新。
- `age = now - startsAt - skew + for_of(alertname)`。
- 查不到这条规则 → **按 0 加**，并计数 `forUnknown`（`/status` 可读）。不猜、不默认 60。
- `--blind-for`：反证开关，不加 `for`（回到 145 的行为）。

**为什么不用 `activeAt`**：AM 的 `/api/v2/alerts` 只有 `startsAt`/`endsAt`/`updatedAt`，
不转发 `activeAt`。升级进程能拿到的只有 `startsAt`，所以只能用规则表把它翻译回去。

### 实测（本机，`--after 30 --dry-run`，同一份"startsAt 在 10 秒前"的载荷）

| 编号 | 起法 | 结果 |
| --- | --- | --- |
| A 默认 | 读规则表 | **升级**：`（72 秒；钟差 +0.011 秒（校准 6 秒前），起算点 +60 秒（for 60 秒））`；`/status` 里 `forRules=25`、`forUnknown=0`、`rulesAge=13.0` |
| B `--blind-for` | 不加 for | **不升级**：同一份载荷在日志里出现 **0 次**（10 < 30） |

A 的 72 秒 = 10 秒（startsAt 到现在）+ 60 秒（for）+ 2 秒（轮询延迟）。

### 进 CI：`verify-alert-escalation.py` 补 D3（第 11 项）

| 编号 | 起法 | 结果 |
| --- | --- | --- |
| 主路 | 默认 | **11/11**，D3 打"把 for 加回去按 72.7 秒升了；不加只算 21.7 秒、没升——规则表 25 条" |
| 反证 | `--blind-for` | **10/11，只 D3 红**："P：规则表=0 条、判据=钟差 -0.002 秒；Q：算成 21.0 秒、升级时间=0.0" |

D2 与 D3 各自关掉对方那一层：D2 的两个实例都带 `--blind-for`（只测钟差），
D3 的两个实例只差 `--blind-for`（只测 for）。若不拆，D2 的载荷（`YichenServiceDown`，
`for: 60s`）在加了 for 之后会算出 `40 − 30 + 60 = 70 > 30`，D2 立刻假红——这是 143
"反证开关只该影响被反证的那条判据"的同一课。

### 边界

- 只改"多久没人管"这一处；`TRACKED["first"]` 仍记本机首次看见的时刻。
- 规则表以 Prometheus 为准（`startsAt` 是它打的），与 AM 的配置不一致时信 Prometheus。
- 不解决"`for` 期间还没告警"：`for: 10m` 的规则在 pending 那 10 分钟里没有任何东西能喊人，
  那是 `for` 本身的取舍。

### 改动

`scripts/alert-escalate.py`：`FOR_TABLE`/`FOR_AT`/`FOR_ERR`、`fetch_rules()`、`rules_loop()`、
`for_of()`、`judge_age(now, started, alertname)` 加 `for`、`STATS["forUnknown"]`、
`/status` 五个新字段、参数 `--rules-interval`/`--blind-for`、启动日志与 docstring。
`scripts/verify-alert-escalation.py`：补 D3、`esc2(..., blind_for)`、`--blind-for`。
`docs/design/age-starts-at-for.md`。

### CI 验收（run `51930288653` 全绿 53:28）

| job | 结论 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | success | 1:03 |
| 集成验证 A · 业务链路 | success | 18:00 |
| 集成验证 B · 调度 · 告警 · 故障注入 | success | 51:59 |

B 的第 49 步（escalation，11 项含 D3）**114 秒**，比 145 的 95 秒多 19 秒——
D3 要在 `:9105` 上连起两个实例、各等一条 10 秒前的告警。第 47 步 142 秒、第 45/46 步与基线持平。
**D3 在 CI 里第一次真跑就绿了**：CI 的 Prometheus 规则表读得到 25 条，`for` 加成生效。

顺手修的一处：`verify-alert-escalation.py` 起 `alert-escalate` 时现在**显式传 `--prom`**。
之前靠环境变量 `PROM`，CI 与本机一旦不同就是两套前提——这类"默认值恰好对"的地方
正是这条链路前几轮反复出问题的地方。

## 2026-12-26（第一百四十五轮）：升级判据的尺子

### 现象：`--after 600` 是拍在"两机同步"上的

`alert-escalate.py` 判"这条告警多久没人管了"，用的是 `time.time() - startsAt`。
`startsAt` 是 **Prometheus 的**钟（规则评估那刻它自己打的），`time.time()` 是本机的钟。
它的参数表里只有 `--am`，连 Prometheus 地址都没有——这个减法从 145 之前从没被校准过。

60 秒钟差放在 600 秒阈值上：

| 真实已经多久 | 钟差 +60（对方快） | 钟差 −60（对方慢） |
| --- | --- | --- |
| 10 分 0 秒 | 算成 9 分 → **晚 1 分钟才喊** | 算成 11 分 → 到点喊 |
| 9 分 0 秒 | 8 分 → 不喊 | 10 分 → **提前 1 分钟喊** |

上一轮（144）给 guard 配了尺子，但**升级这条线比 guard 更依赖它**：guard 判"心跳新不新"，
升级判"要不要再喊一个人"。

### 判据：不知道的时候往"早喊"那边错

`--prom`（默认 9090）+ `--calibrate-interval`（60 秒）+ `--calibrate-stale`（300 秒）
+ `--skew-slack`（5 秒），算法与 144 同一套（`time()` 是 scalar，值在 `result[1]`）。

与 guard 不同的是**过期不判 alarm**：升级进程的输出是"再喊一个人"，不是状态判据，
把"我校准过期了"混进去会让语义乱掉。过期只改一件事——这次按不知道算，而不知道时：

| 错的方向 | 后果 |
| --- | --- |
| 偏高 `age + slack` | 9 分 55 秒的告警提前 5 秒喊一声——多一条消息，可恢复 |
| 偏低 `age - slack` | 已经 10 分钟没人管的告警**再等 5 秒**——这条链路存在的理由就是不让它等 |

所以未知/过期取上界。`--skew-slack` 把"我不知道"量化成 5 秒，日志与 `/status`
里能读到这一次是按哪个值判的。

### 实测（本机，`--after 30 --dry-run`，同一份"40 秒前"的载荷）

| 编号 | 起法 | 结果 |
| --- | --- | --- |
| A 正常 | 默认校准 | **升级**：`[dry-run] 该升级 YichenServiceDown（41 秒；钟差 -0.001 秒（校准 1 秒前））` |
| B 校准了 | `--inject-skew 30` | **不升级**：日志里这台出现 **0 次**（40 − 30 = 10 < 30） |
| C 不知道 | `--blind-calibrate` | **升级**：`（48 秒；未校准：--blind-calibrate，按上界 +5 秒算）` |

A 的 `/status`：`skew=-0.002`、`skewBasis="钟差 -0.002 秒（校准 3 秒前）"`、`calibrateAge=3.0`。

### 进 CI：`verify-alert-escalation.py` 补 D2（第 10 项）

两个独立实例（`:9105`，`--after 30 --dry-run`，不动真群），同一份"40 秒前"的载荷：

| 编号 | 起法 | 结果 |
| --- | --- | --- |
| 主路 | 默认 | **10/10**，D2 打"正常校准（钟差 0.007 秒）按 41.8 秒升了；把钟差改成 +30 后只算 20.9 秒，没升（阈值 30）" |
| 反证 | `--blind-skew` | **9/10，只 D2 红**："Q：算成 51.3 秒、升级时间=1798271082"——不注入钟差，Q 与 P 一样升了 |

只测"Q 不升"会假绿（任何原因不升都算过），所以 P 必须先升：成对才是证据。
`:9105` 要连起两个实例，端口释放用 socket 探测等，不靠 sleep 赌。

### 边界

- 不替代 AM 的 `repeat_interval`：AM 管"还在响就每小时再说一次"，这里管"多久没人管就换个人"。
- 只校准 `startsAt` 这一处减法；`TRACKED` 里的 `first`/`escalated` 都是本机时间，同源相减不用校准。
- `startsAt` 在未来的告警仍跳过，但"未来"判定改用校准后的差。
- 校准值不持久化，重启后重量；`--calibrate-stale` 内会有一次按"不知道"处理。

### 改动

`scripts/alert-escalate.py`：`SKEW` / `SKEW_REAL` / `SKEW_AT` / `SKEW_RTT` / `SKEW_ERR`、
`measure_skew()`、`calibrate_once()`、`calibrate_loop()`、`judge_skew()`、`judge_age()`、
`fetch_firing()` 改判 `judge_age` 并把判据依据带进日志、`/metrics` 两条新指标、
`/status` 六个新字段、参数 `--prom`/`--calibrate-interval`/`--calibrate-stale`/`--skew-slack`/
`--blind-calibrate`/`--inject-skew`。
`scripts/verify-alert-escalation.py`：补 D2、`status_of(port)`、`--esc2-port`、`--blind-skew`。
`deploy/prometheus/metric-coverage.yml`：两条新指标进 `declared_extra` + 白名单（含理由）。
`docs/design/escalate-owns-its-ruler.md`。

### CI 验收（run `51917501168` 全绿 51:45）

| job | 结论 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | success | 1:09 |
| 集成验证 A · 业务链路 | success | 17:56 |
| 集成验证 B · 调度 · 告警 · 故障注入 | success | 50:20 |

B 的第 49 步（escalation，10 项含 D2）**95 秒**——`:9105` 连起两个实例、等一条 40 秒的
告警升级、再换 `--inject-skew` 起第二个，是这一轮多出来的那几十秒。第 45 步 212 秒、
46 步 110 秒、47 步 123 秒与基线持平。

## 2026-12-26（第一百四十四轮）：看门人的尺子得自己带

### 现象：上一轮量出了钟差，这一轮发现量钟差的人手里没尺子

143 把 `CLOCK_SLACK = 5.0` 写进了 guard 的判据：`gap = 现在 - 评估时刻 - SKEW`。
可是 guard 的参数表里**一个 Prometheus 地址都没有**——那个 `SKEW` 是拍出来的 0，
而且从 142 到 143 一直没人注意到"守卫在用一个自己量不了的前提做判断"。

更难看的地方在于尺子的归属：

```
YichenWatchdogGuardDown ──── 保护 ────> guard ──── 需要 ────> Prometheus 的 time()
        ↑                                                            │
        └──────────────── 要喊人就得先知道 Prometheus 挂了 <──────────┘
```

能量钟差的只有 Prometheus，而 Prometheus 恰恰是 guard 要保护的对象。
它停掉的时候，正是 `gap` 最需要准确的时候；而旧代码在那个时候仍然拿一个
固定的 0 去减，判得比谁都自信。

### 判据

1. `--prom`（默认 `http://127.0.0.1:9090`）+ `--calibrate-interval`（默认 60 秒）：
   guard 后台起一个校准线程，读 `time()` 算钟差（往返中点）。
2. 量不到就**保留旧值**并把错误暴露在 `/status` 的 `calibrateErr` 里——
   不静默当成 0，那是 143 之前的状态。
3. `--calibrate-stale`（默认 300 秒）：校准值超过这个岁数没更新 → 判 alarm，
   note 直接写"判据已经不知道两台机器差多少"+ 校准源 + 最后一次错误。
   **只在"曾经成功过"之后才判**，否则 Prometheus 从未就绪的机器上会一启动就报警。
4. `/metrics` 加 `yichen_watchdog_skew_seconds`、`yichen_watchdog_calibrated_age_seconds`
   （从没成功报 `NaN`，不用 -1——142 已经吃过这个亏）。

### 实测（三项，都为夜里本机实跑）

| 场景 | 起法 | 结果 |
| --- | --- | --- |
| 正常 | 默认 | ok，note："心跳里的评估时刻落后 7.1 秒；钟差 -0.001 秒（校准 2 秒前）" |
| 不校准 | `--blind-calibrate`，同一条 100 秒前的心跳 | **ok，gap 102.1**（拿 0 减，判得理直气壮） |
| 校准了 | `--inject-skew -40`，同一条心跳 | **alarm，gap 142.1**（校准真进了判据） |
| 尺子被冻住 | `docker pause yichen-cloud-prometheus-1` + `--calibrate-stale 20` | **alarm**："校准 26 秒没更新（上限 20）——判据已经不知道两台机器差多少，校准源 http://127.0.0.1:9090 的最新错误：TimeoutError: timed out"；`unpause` 后回 ok |

第二行和第三行是同一份载荷、只换一个开关：102.1 是**错的**（真值 142.1），
差别正好是那 40 秒的钟差。

### 进 CI：guard-liveness 补 D3

真跑里 D3 用的是**独立实例**（`:9104`，`--calibrate-interval 2 --calibrate-stale 15`），
`docker pause` 用 `try/finally` 包住——否则一次异常就会留下一台被冻住的 Prometheus，
后面 CI 的每一步都会跟着崩。

| 编号 | 命令 | 结果 |
| --- | --- | --- |
| 主路 | `verify-alert-guard-liveness.py --yes` | **11/11**，D3 打"Prometheus pause 期间判 alarm，note：校准 15 秒没更新（上限 15）——判据已经不知道两台机器差多少，校准源 http://127.0.0.1:9090 的最新错误：TimeoutError: timed out（校准年龄 16 秒）" |
| 反证 | `--blind-calibrate` | **10/11，只 D3 红**："校准年龄读数=False、pause 前 ok=True、pause 后 alarm=False，note：心跳里的评估时刻落后 47.3 秒；钟差 +0.000 秒（未校准：--blind-calibrate）" |

反证那一行正是这一轮要说的事：Prometheus 被冻住了，guard 还在判 ok，
而且它判 gap 用的那个 47.3 秒自己也承认是"未校准"的。

### 边界

- 不替代 NTP：这是守卫**给自己判据**校准，不是给机器校时。
- 校准值不持久化：重启后重新量，最长 `--calibrate-stale` 内会有一次不知道。
- 只校准 guard 这一环：sink / forward / escalate 的秒级判据仍在各自脚本侧按 143 的方式处理。
- 间隔不能太短：`time()` 是 scalar 查询，`--calibrate-interval 2` 只用于反证。

### 改动

`scripts/watchdog-guard.py`：STATE 加 `skew`/`calibratedAt`/`calibrateErr`、
`measure_skew()`、`calibrate_loop()`、`judge()` 里校准过期判 alarm + `gap = now - anchor - skew`、
参数 `--prom`/`--calibrate-interval`/`--calibrate-stale`/`--blind-calibrate`/`--inject-skew`、
`/status` 与 `/metrics` 新字段、启动日志。
`scripts/verify-alert-guard-liveness.py`：补 D3、`--blind-calibrate`、`--prom-container`、
独立实例端口沿用 `--clock-port`。
`deploy/prometheus/metric-coverage.yml`：两条新指标进 `declared_extra` + 白名单（含理由）。
`docs/design/guard-owns-its-ruler.md`。

### CI 验收（run `51903578850` 全绿 52:38）

| job | 结论 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | success | 1:06 |
| 集成验证 A · 业务链路 | success | 18:07 |
| 集成验证 B · 调度 · 告警 · 故障注入 | success | 51:16 |

B 的第 47 步（guard-liveness，11 项含 D3）**149 秒**，比 143 的 116 秒多 33 秒——
D3 要等校准过期 15 秒再等 Prometheus 恢复，这段是新的固定成本。
第 45 步 209 秒、第 46 步 108 秒与基线持平。**D3 在 CI 里第一次真跑就绿了**，
不是只在夜里本机手工验过。

## 2026-12-26（第一百四十三轮）：判据在减两台机器的钟，先把钟差量出来

### 现象：每个秒级判据都自带一个没写出来的偏置

| 判据 | 减的是什么 |
| --- | --- |
| watchdog C2 / E1 | `receivedAt`（本机 sink）− 注解时刻（Prometheus） |
| guard gap | `现在`（本机）− 注解时刻（Prometheus） |
| latency-budget 等 | `receivedAt`（本机）− `startsAt`（Prometheus） |

两机差 30 秒，判据整体平移：`≤40` 实际变成 `≤10`（假红）、`>120` 变成 `>90`（假绿）。
过去几轮没有一处写出来，也没有一处量过。

### 钟差是可测的

Prometheus 的 `time()` 直接报它那边的现在几点（**scalar**，值在 `result[1]`）。本机三次实测：

| 次数 | Prometheus − 本机（往返中点） | 往返 |
| --- | --- | --- |
| 1 | **+0.007 秒** | 16 ms |
| 2 | **+0.000 秒** | 2 ms |
| 3 | **+0.001 秒** | 2 ms |

本机两机几乎完全同步——这既解释了过去几轮判据为什么一直勉强能用，也解释了它为什么一直没暴露。

### 判据

- 开跑先量 `SKEW`，A 段前打一条 info："两机时钟差 +0.005 秒（往返 16ms）——秒级判据按它校准"。
- `lag_of(r, s) = r - s - SKEW`，C2 / E1 都改判它，并且**补上下界** `>= -CLOCK_SLACK`——
  141 遗留的那个"未来时刻算作最新鲜"的病，脚本侧也一并修了。
- `|SKEW| > CLOCK_SLACK`（5 秒）→ **C2 直接拒判**："两机时钟差 +60.0 秒（超过容差 5，往返 16ms）
  ——秒级判据全部不可信，先校时；不是判不了新鲜，是这么判没有意义"。
- D2 的 `t_now - s` 同样减钟差，但减的是 **`SKEW_REAL`**（实测值），不是可被反证开关覆盖的 `SKEW`。

### 实测

| 编号 | 命令 | 结果 |
| --- | --- | --- |
| 主路 | 不加开关 | **12/12**，C2 打"等到了一条 ≤40 秒的 [25.7]；全部 [25.7, 45.7, 65.7] 秒……两机时钟差 +0.005 秒（往返 16ms，判据已按它校准）" |
| 反证 A | `--inject-skew 60` | **11/12，只 C2 红**（拒判）；D2 仍绿（落后 177.9 秒 > 100） |
| 反证 B | `--inject-skew 3` | **12/12**，C2 打"等到了一条 ≤40 秒的 **[39.7, 4.7]**；全部 [39.7, 59.7, 4.7] 秒……两机时钟差 +3.000 秒" |

反证 B 里那个 **39.7** 就是校准生效的直接证据：一条真实落后 42.7 秒的心跳，减掉 3 秒钟差后
以 39.7 通过——不校准它会被判成 42.7 > 40 而假红。

### 第一版错了：反证开关污染了别的判据

第一版把 `SKEW` 直接减进 D2 的 stale。反证 A 立刻出现**两处红**：

```
[FAIL] D2 只有时刻能揭穿 — 落后 [63.5, 63.5, 63.5, 63.5, 63.5, 63.5] 秒，没超过 100
```

真实的 177.9 秒被那个伪造的 `SKEW=60` 算成了 63.5，低于下限 100 → 假红。
**反证开关只该影响被反证的那条判据**，所以拆出 `SKEW_REAL`（实测值，任何开关都不改），
D2 这类物理量用它。重跑后 A 变成 11/12、只 C2 红。

### 改动

`scripts/verify-alert-watchdog.py`：`CLOCK_SLACK = 5.0`、`prom_skew()`、`lag_of()`、
`SKEW` / `SKEW_REAL` / `SKEW_RTT` / `SKEW_ERR`、`--inject-skew`、C2 拒判与上下界、
E1 同改、D2 用 `SKEW_REAL`、docstring 补钟差段与反证开关清单。
`docs/design/clock-skew-calibration.md`（上一轮已提交，本轮补实测）。

### CI 验收（run `51897937041` 全绿 51:48）

| job | 结论 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | success | 52 秒 |
| 集成验证 A · 业务链路 | success | 18:01 |
| 集成验证 B · 调度 · 告警 · 故障注入 | success | 50:42 |

B 的第 45 步（watchdog，12 项）**212 秒**——C2 的 `--fresh-wait` 120 秒加上首次量钟差的
往返，是本轮多出来的那几十秒；第 46 步 117 秒、第 47 步 116 秒与基线持平。

## 2026-12-26（第一百四十二轮）：心跳的时刻是两台机器相减，减出负数就没人喊

### 现象：一条"未来"的心跳让看门人判定链路恢复

`gap = 现在 - 评估时刻` 是个减法，两头来自两台机器（guard 本机 / Prometheus 那台），
而判据只写了上界 `gap > max_gap`——负数永远不成立。本机实测（`--max-gap 20 --grace 5`）：

| 灌进去的评估时刻 | guard 状态 | gap | 推给群的内容 |
| --- | --- | --- | --- |
| 现在 **+60** 秒 | **ok** | **-57.9** | `resolved｜心跳恢复：心跳里的评估时刻落后 -59.9 秒` |
| 现在 −60 秒 | alarm | 62.1 | `firing｜心跳里的评估时刻落后 60.1 秒（上限 20）` |
| 现在 −1 秒 | ok | 6.1 | `resolved｜心跳里的评估时刻落后 4.1 秒` |

第一行的完整时序：宽限期到点先喊 `启动 5 秒仍没收到任何心跳`，紧接着那条未来时刻的心跳到达，
`-59.9 > 20` 不成立 → 状态翻 ok → 推 `resolved`。**故障期间群里收到的是一条"心跳恢复"，
依据是"落后负 60 秒"。** 同时 `yichen_watchdog_gap_seconds` 报 `-57.9`，规则里任何 `> N` 都不碰它。

两台钟只要差一分钟（NTP 没同步、虚拟机迁走后时钟跳变、容器休眠补偿），这条最后防线就**永远 ok**。

### 第二个面：哨兵 `-1` 与合法值重叠

没收到过心跳时报 `-1`，而"评估时刻在未来 1 秒"算出来**恰好也是 -1**——抓指标的人分不开
"还没收到过"和"两机差一秒"。这是同一个病：用合法值域里的数当"没有"。

### 判据

- guard：`gap < -CLOCK_SLACK`（`--clock-slack`，默认 5 秒）→ **alarm**：
  "评估时刻在未来 X 秒（容差 5）——两机时钟不同步，判据已失效"。此时判据已无判别力，
  唯一正确的动作是把这件事说出来，而不是继续冒充链路正常。
- metrics 哨兵：没收到过心跳改报 **`NaN`**，`-1` 回到合法值域，负数一眼可疑。
- 上界不动，`--naive` 模式不受影响（它用本机时刻，天然没有负值）。

### 实测

| 编号 | 做法 | 结果 |
| --- | --- | --- |
| 主路 | `verify-alert-guard-liveness.py --yes` | **10/10**，D2 打"判 alarm；note：心跳里的评估时刻在未来 58.8 秒（容差 5）——两机时钟不同步，判据已失效；灌回正常心跳后回 ok" |
| 反证 | 加 `--blind-clock`（实例 `--clock-slack 99999`） | **9/10，只 D2 红**："没让它 alarm（state{alarm}=1 有=False），note：心跳里的评估时刻落后 -40.8 秒" |
| 哨兵 | 未收到心跳读 `/metrics` | `yichen_watchdog_gap_seconds NaN` |

D2 起**独立实例**（`--clock-port`，默认 :9104）：:9101 那头 AM 的真心跳每拍都把评估时刻换回
本机时间，会把灌进去的未来时刻顶掉；独立实例上没有别的写入者，结论确定。

### 改动

`scripts/watchdog-guard.py`：`--clock-slack`（默认 5）+ `judge()` 下界判 alarm、docstring 补第三条、
启动日志打容差、`gap_seconds` 哨兵 `-1` → `NaN`。
`scripts/verify-alert-guard-liveness.py`：新增 D2（9→10 项）、`--clock-port`、`--blind-clock`、
`guard_metric_from()` 抽出来读任意实例。`docs/design/clock-skew-negative-gap.md`（新）。

### CI 验收

run `51886094663` 全绿，**51:28**（02:47:37Z → 03:39:05Z）：

| job | 耗时 |
| --- | --- |
| 格式 + 静态检查 + 单测 | 58 秒 |
| 集成验证 A · 业务链路 | 17:30 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 50:11 |

第 47 步 guard-liveness（新 D2 就在这一步里跑）**125 秒**，上一轮同一步 116 秒——独立实例加
一次未来时刻注入多花 9 秒，符合预期。

## 2026-12-26（第一百四十一轮）：心跳新鲜度，注释写 40 秒、代码判 90 秒

### 现象：同一件事写了两个数

`verify-alert-watchdog.py` 的 docstring 说 C2 判 `≤ 40 秒`，代码里 `FRESH_MAX` 是 **90**。
判据执行的是 90，40 只活在注释里——**注释不判，代码判**。

而实测已经贴到 90 了：

| 轮次 | 场景 | 手上这批 lag |
| --- | --- | --- |
| 139 主路 | 正常 | `[70.7, 15.7, 35.7]` |
| 140 主路 | 正常 | `[8.7, 28.7, 48.7]` |
| **141 主路** | 正常 | **`[48.7, 68.7, 88.7]`** |

88.7 离 90 只剩 1.3 秒，旧判据下一次就可能假红。

### 第一版设计错了：不能判"手上每条都新鲜"

第一版做两层（全部 ≤90 + 至少一条 ≤40），主路立刻红：

```
[FAIL] C2 心跳新鲜 — 落后 [48.7, 68.7, 88.7] 秒，全部超过 40（最紧 48.7）——没有一条是刚评估的
```

这三条是**真实心跳**：间隔 20 秒、lag 每条 +20 秒递增、`startsAt` 完全相同——AM 把**同一份缓存**
重推了三次（131 已论证）。上游是活的，只是这批没赶上新评估。判"每条都新"必假红，撤回。

### 判据（落地）：能等到一条新的

C2 = 在 `--fresh-wait`（默认 120 秒）内**等到过一条 lag ≤ 40 秒的**心跳；detail 同时打出
"等到的那个值"和"手上全部 lag + 最旧那条"，并注明"最旧的是 AM 重推的缓存，不算故障"。

| 手上这批 | 新判据 |
| --- | --- |
| 全是 20 秒前的同一份新缓存 | 绿（立刻等到） |
| 48 / 68 / 88（旧缓存重推） | 绿（等几秒就有新的） |
| 全是 60 秒且不再变 | **红**（窗口内等不到） |

E1 同步用 40 秒那一层。`FRESH_MAX = 90` 保留，但只给 D2 的 `floor = max(60, FRESH_MAX+10, pause*0.6)`
用，不再是 C2 的判据——它作为"C2 上限"本身就是这次的病根。

### 实测

| 编号 | 命令 | 结果 |
| --- | --- | --- |
| 反证 A | `--inject-cadence 20 --inject-stale 60 --fresh-wait 8` | **11/12，只 C2 红**："8 秒内没等到 ≤40 秒的心跳，手上全部落后 [59.2, 59.2, 59.2]" |
| 主路 | 不加开关 | **12/12**，C2 打"等到了一条 ≤40 秒的 [31.7]；全部 [31.7, 51.7, 71.7] 秒（最旧 71.7 是 AM 重推的缓存，不算故障）" |
| 回归 deadman | 无开关 | **9/9** |

反证 A 的关键是 `--inject-stale`：注入的三条自身合法（间隔 20 秒 → C1 绿），只有时刻旧 60 秒，
再用 8 秒短窗口保证窗口内真的没有新的。

### 改动

`scripts/verify-alert-watchdog.py`：新增 `FRESH_TIGHT = 40.0` 与 `--fresh-wait`（默认 120）、
`--inject-stale`；C2 改成"窗口内等到一条 ≤40 秒的"，detail 打出全部 lag 与最旧值；E1 用 40 秒；
`inject_cadence()` 支持注解时刻比到达时刻早 N 秒；docstring 的 C2 / E1 两行与新判据对齐。
`docs/design/freshness-two-tier.md`（新）。

### CI 验收

run `51880059912` 全绿，**51:31**（01:51:31Z → 02:43:02Z）：

| job | 耗时 |
| --- | --- |
| 格式 + 静态检查 + 单测 | 50 秒 |
| 集成验证 A · 业务链路 | 18:12 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 50:29 |

B 关键步：45 watchdog（含 C1 节拍 / C2 新鲜）208 秒、46 deadman 114 秒、47 guard-liveness 116 秒。

## 2026-12-25（第一百四十轮）：AM 里在不在，先问这是谁的

139 给心跳立了 `probe` 标签。这一轮把它变成通用约定，用到所有"AM 里有没有某条告警"的判据上。

### 现象

三处判据直接问 AM"某条告警在不在"，查询只按 `alertname` 过滤，不分来源：

| 脚本 | 判据 | 被同名探针污染时 |
| --- | --- | --- |
| `verify-alert-deadman.py` B3 | AM 里**查不到** `YichenAlertPipelineDead` | **假红** |
| `verify-alert-watchdog.py` D3 | 暂停期间 AM 里**没有** `YichenPrometheusSelfDown` | **假红** |
| `verify-alert-guard-liveness.py` B3 | AM 里**查得到** `YichenWatchdogGuardDown` | **假绿** |

假绿比假红危险：假红只是多查一圈，假绿是这一项从此永远过。

这不是假想：135 的升级探针就用真名 `YichenServiceDown` 灌进 AM，138 的心跳正是被它污染的——
那一轮只修了心跳侧（按 instance 认领），"AM 里在不在"这三处没动。

### 约定

**任何验证脚本往 AM 灌的探针，labels 必须带 `probe="<脚本名>"`。**

这条约定其实半场就在执行：`verify-alert-grouping.py`（`probe=<用例名>`）、
`verify-alert-grouping-resolved.py`（`probe=neg-<时间戳>`）、`verify-alert-delivery-retry.py`
（`PROBE_LABEL`）都在用。缺的是：契约没写下来、没在"在不在"判据里用、135 的探针没打标。

### 判据

每个脚本内加两个纯函数（保持"零依赖、各脚本自带"的风格）：

| 函数 | 返回 | 用在哪 |
| --- | --- | --- |
| `owned(alerts)` | 不带 `probe` 标的记录 | 三处判据都只看它 |
| `probes(alerts)` | 带 `probe` 标的记录 | 只在 detail 里报"另有 N 条探针被排除" |

detail 必须打出被排除的条数——**沉默的过滤等于没有过滤**：哪天探针没打标，detail 里看不出
"我排除了 0 条"，人会以为过滤在工作。

### 实测

| 编号 | 命令 | 结果 |
| --- | --- | --- |
| A | deadman `--inject-presence`（灌**带** probe 的同名告警） | **9/9**，B3 detail 出现"另有 1 条探针被排除" |
| B | deadman `--inject-presence --blind-probe`（灌**不带** probe 的） | **8/9，B3 红**："AM 里居然有 1 条 YichenAlertPipelineDead" |
| C | watchdog `--inject-presence` | **12/12**，D3 详情"另有 1 条探针被排除" |
| D | guard-liveness `--inject-presence` | **9/9**，B3 详情"另有 1 条探针被排除" |
| E | escalation 回归（探针新加了 probe 标） | **9/9**，升级/清账逻辑不受影响 |

A 绿 + B 红成对才有意义：A 证明"带标的被排掉"，B 证明"不带标的真的会骗过判据"——这条约定
不是美化，是判据正确性的前提。

### CI 验收

| 项 | 结果 |
| --- | --- |
| run | `51775993852`（head `31db82a`），**全绿 52:03** |
| verify | 8 步 / 64 秒 |
| A 业务链路 | 44 步 / 1084 秒 |
| B 调度·告警·故障注入 | 62 步 / 3030 秒 |
| 第 45 步 watchdog（**本轮改 D3**） | 201 秒 success |
| 第 46 步 deadman（**本轮改 B3**） | 129 秒 success |
| 第 47 步 guard-liveness（**本轮改 B3**） | 105 秒 success |

三步都在 CI 上跑过、都绿，说明 `owned()` / `probes()` 在 Linux runner 的 AM（同样有历史探针残留）
上同样成立——不是只在本地那台 AM 上碰巧没探针。

### 改动

`scripts/verify-alert-deadman.py`：新增 `owned()` / `probes()` / `inject_presence()` 与
`--inject-presence`、`--blind-probe`；B3 改看 `owned()`，detail 打排除数。
`scripts/verify-alert-watchdog.py`：同样三个函数 + `--inject-presence`、`--blind-presence`；
D3 改看 `owned()`。
`scripts/verify-alert-guard-liveness.py`：同样三个函数 + `--inject-presence`；B3 的等待与判定
都走 `owned()`，detail 打排除数。
`scripts/verify-alert-escalation.py`：`am_fire()` 的探针加 `probe="escalation"`。
`docs/design/am-presence-ownership.md`（新）。

## 2026-12-25（第一百三十九轮）：心跳的节拍

138 认清了"谁的心跳"。这一轮问下一层：**收到的那几条，够不够像个心跳**。

### 现象

`C1 心跳到达` 的判据是 `len(beats) >= 2`，间隔只打印、不判：

```
[PASS] C1 心跳到达 — 2 条，间隔 [20.0] 秒（repeat_interval 15s）
```

| 实际收到的 | 138 的 C1 |
| --- | --- |
| 两条相隔 20 秒（AM 按 15s repeat 在推） | PASS |
| 两条相隔 2 秒（138 反证 B 里注入器连发时就是这样） | **PASS** |
| 两条相隔 800 秒（断了十几分钟再补两条） | **PASS** |

第一条是"心跳在走"，后两条都不是。

### 第一版设计错了：不能判"评估时刻有没有变"

第一版加了"至少两个不同的注解时刻"。主路立刻红：

```
[FAIL] C1 心跳节拍 — 3 条的注解时刻全是同一个（[1798183848.336]）——重放的是同一份缓存
```

落盘里三条 `receivedAt` 相隔 15/20 秒，`annotations.description` 与 `startsAt` **完全一样**。
原因就是 131 论证过的：**AM 对同一条 firing 做 repeat 时推的是缓存，注解不会刷新**。
时刻不变是正常行为。第三条判据撤回，交给 C2 / D2 / E1 去看"时刻"。

### 判据

| 项 | 判据 |
| --- | --- |
| 条数 | ≥ 3（两个间隔才看得出节拍） |
| 每个间隔 | `8 ≤ gap ≤ 60` 秒（下限挡 group_interval 5s 内的连发，上限挡断了很久再补） |

detail 仍打"注解时刻 N 个不同"，只作信息，不判。

### 反证怎么进门：外部写入会被擦掉

第一版反证是"起脚本 → 从外面往落盘追加 3 条"，跑了两次都是绿的。查下来 C0 判完要**擦两遍**
（第二遍迟 6 秒），外部写入正好落在擦除窗口，`grep -c` 当时数得到，最终文件里 0 条。

改成脚本内开关 `--inject-cadence N`：擦完之后、C 段之前注入 3 条相隔 N 秒的假心跳，时刻从
`SINCE` 起算（否则被自己的时间窗滤掉）。这是"反证失败先查反证到底进了没"的第三次复发。

### 顺手挖出 138 的一个缺陷：C0 探针会一直重推

反证 A 跑到 D 段时 `D2` 红成"心跳的注解里没有可解析的评估时刻"。落盘里 D 段那 6 条
`description` 全是 `route-probe 不带 instance`——C0 的路由探针。138 给它设了 `endsAt = now+15s`，
注释写着"判完必须已经死了"，但实测 AM **过了 endsAt 还按 `repeat_interval` 重推了 90 秒**
（`resolve_timeout: 1m` 才清）。探针没有数字，混进 C/D 段就把 D2 判成"拿不到时刻"。

两层修：

1. 探针打 `probe="route-c0"` 标签，`heartbeats()` 见到带 `probe` 标签的记录直接跳过；
2. `probe_route()` 判完立刻往 AM 送一条 `endsAt` 在过去的同 labels 告警，让它转 resolved 闭嘴。

这也解释了 138 主路 C1 报的 `间隔 [20.0]` 里可能混着探针——探针的 receivedAt 间隔恰好也是
20 秒，条数判据看不出区别。

### 实测

| 编号 | 动作 | 结果 |
| --- | --- | --- |
| 函数级 9 组 | 直接喂 `cadence()`：2 条 / 800 / 2 / 7.9 / 61 为红，8 / 60 / 20 / (20,2) | 边界 8 与 60 绿，7.9 与 61 红 |
| 反证 A | `--inject-cadence 1` | **11/12，只 C1 红**：`间隔 [1.0, 1.0]`；C2 绿、D2 绿 |
| 反证 B | `--inject-cadence 90` | **11/12，只 C1 红**：`间隔 [90.0, 90.0]` |
| 主路 | 不加开关 | **12/12**，`3 条，间隔 [20.0, 20.0] 秒，注解时刻 2 个不同` |

反证 A 前三次是假的：A2 外部注入被擦（最终文件 0 条）、A3 描述里没数字把 C2 带红、
A5 里 `{:.6e}` 把时刻精度丢成 `1.798185e+09`，C2 报落后 430 秒。**注入器自己的格式化也会
骗过判据**，改用 `repr()`。

### CI 验收

| 项 | 结果 |
| --- | --- |
| run | `51754738935`（head `3942e23`），**全绿 51:16** |
| verify | 8 步 / 49 秒 |
| A 业务链路 | 44 步 / 1125 秒 |
| B 调度·告警·故障注入 | 62 步 / 3015 秒 |
| 第 45 步 watchdog（**本轮改**） | **205 秒** success（138 同一步 194 秒，+11 秒） |
| 第 46 步 deadman | 123 秒 success |

第 45 步只涨 11 秒，比设计里估的 30 秒少：C 段等第 3 条时，头两条常常已经到了，
真实等待只有一条的间隔（20 秒左右），不是三条。

### 改动

`scripts/verify-alert-watchdog.py`：新增 `CADENCE_MIN/MAX`、`cadence()` 判据与 `inject_cadence()`
反证注入；C 段从等 2 条改为等 3 条，`C1` 改名"心跳节拍"并按间隔判定；`heartbeats()` 跳过带
`probe` 标签的记录；`probe_route()` 探针打 `probe="route-c0"` 标、判完送 resolved；
新增 `--inject-cadence` 参数；docstring 的十一项改十二项（补上 138 漏掉的 B2 / C0 描述）。
`docs/design/heartbeat-cadence.md`（新）。

## 2026-12-25（第一百三十八轮）：心跳是谁的

137 收尾时留了一句"下一轮做验证脚本互相污染"。这一轮把它做掉：**心跳不按 alertname 认领，
按"有没有 instance"认领**。

### 现象

137 本机预跑 44 步时，`C2 心跳新鲜` 报"落后 `[49.7, 1798161189.0]` 秒"。第二条来自 135 的
反证探针：它为了走真升级逻辑用了真名 `YichenWatchdog`，instance 是
`escalation-probe-f1-…:9999`，路由只看 alertname，于是被推进 `:9101` 心跳落盘口；它的
description 里只有"f1 号探针"，被 `BEAT_NUM` 抠出 `1.0` → 落后 17.98 亿秒。

两个方向都危险：**假红**是去查一圈发现上游好好的；**假绿**更糟——别人造的新鲜记录能把
冻住的心跳盖过去（和 136 抓的是同一个病）。

### 第一版设计错了，实测把它掰回来

第一版写的是"`instance` 必须等于 `up{job="prometheus"}` 的 instance"。跑起来立刻红：

```
[FAIL] B2 AM 里有心跳 — AM 里同名 1 条，没有一条来自 instance=localhost:9090（实际 instance：['-']）
```

真心跳的 labels 只有 `alertname / application / bot / severity`，**没有 instance**——
expr 是 `timestamp(vector(1))`，`vector(1)` 不带标签。于是判据改成"**没有 instance**"：

| 记录 | instance | 认不认 |
| --- | --- | --- |
| Prometheus 真规则发的 | 无 | 认 |
| deadman / guard-liveness 灌的假心跳 | 无 | 认（它们就是要冒充心跳） |
| 135 的升级探针 | `escalation-probe-f1-…:9999` | **不认** |

加第二个维度 `since`：只认落盘清空之后收到的记录。清空仍做，但**判据不依赖清空**——
清场掩盖不了运行期间别人写进来的东西。

### 两层：路由别再往这条路上送

```yaml
- matchers: ['alertname="YichenWatchdog"', 'instance=""']
```

实测（起临时 sink 在 9101）：

| POST 到 AM | 9101 收到 |
| --- | --- |
| 带 `instance=route-probe-inst:9999` | **0 条** |
| 不带 instance | **1 条** |

脚本里的过滤照留：路由是配置，随时会被人改回去。这条路由在验证脚本里也变成了一项判据
（`C0 路由只放真心跳`：往 AM 里同时塞一条带 instance、一条不带，前者必须 0 条到达、后者 ≥1 条）。

C0 自己修了三版才好，全部是"探针的寿命"问题：

| 版本 | 探针 `endsAt` | 现象 |
| --- | --- | --- |
| 1 | now+2s | 两条都不落盘——AM 还没排队推，它就过期了（判据读 0 / 0） |
| 2 | now+8s | C0 判 0 / 0 红，而 C 段紧接着报"拿不到注解时刻"——AM 十几秒后才推 |
| 3 | now+15s | C0 判 0 / 1 绿；探针在 C 段之前已死，不再污染；另外判完**擦两遍**落盘（中间等 6 秒），把迟到的推送也清掉 |


### 反证（三条）

| 编号 | 动作 | 结果 |
| --- | --- | --- |
| A | 跑着的时候往落盘追加 12 条 135 形状的假心跳（带 instance，描述写"f1 号探针"） | **12 / 12**，日志"已按 instance 排除：{'escalation-probe-f1-inject:9999': 12}" |
| B | 追加 12 条**不带 instance**、注解时刻 `0` 的心跳 | **C2 红**，`落后 [1798175137.0, 1798175139.0] 秒`，11 / 12 |
| C | `--blind-identity`（退回只按 alertname）+ 同一条 A | **C2 红**，`落后 [1798175407.0, 1798175409.0] 秒`，10 / 12 |

C 是这一轮的"红证"：同一条假记录，旧判据就中招，新判据视而不见——收窄的是"谁"，不是"松紧"。

反证 B 第一版也没验成：注入器给 frozen 那条也带了 `instance: localhost:9090`，被新判据
挡掉，于是绿。**反证本身也会被自己的判据挡掉**——改注入器（frozen 不带 instance）后才红。
和 137"反证 A 第一次没验成"是一类教训：反证失败先查"我的反证到底进了没"。

### 回归

| 项 | 结果 |
| --- | --- |
| 44 watchdog（AM 路由收窄后，含新的 C0） | **12 / 12** |
| AM 配置守卫（改过 yml） | **6 / 6** |
| 45 deadman | 9 / 9 |
| 46 guard-liveness | 9 / 9 |
| 135 escalation（探针现在只落 9099） | 9 / 9 |
| 136 chain-coverage | 6 / 6，`CHECKS=6 PASS=6` |

顺带现场重演了 137：路由实验的 sink 没退干净时，watchdog 立刻红在
`端口 9101（落盘接收端）被占用，先看是谁再决定`，并把 `lsof` 命令打给人——**没替我杀**。

### CI 验收

| 项 | 结果 |
| --- | --- |
| run | `51730341376`（head `8cc03b3`），**全绿 51:31** |
| verify | 8 步 / 49 秒 |
| A 业务链路 | 44 步 / 1094 秒 |
| B 调度·告警·故障注入 | 62 步 / 3027 秒 |
| 第 45 步 watchdog（**本轮改，含 C0**） | **194 秒** success（上一轮同一步 168 秒，多出来的 26 秒就是 C0） |
| 第 46 步 deadman（AM 路由收窄后） | 130 秒 success |

第 45 步的耗时是关键证据：判据从 11 项变 12 项、多一轮"塞两条探针 + 等 20 秒 + 擦两遍"，
耗时同步长出来 26 秒——**不是改完直接绿，是跑完才绿**。

### 改动
`scripts/verify-alert-watchdog.py`：`heartbeats()` 加 `no_instance` / `since` 两个过滤；
新增 `probe_route()` 与判据 `C0 路由只放真心跳`（11 项 → 12 项）；
新增 `beat_list()`（本进程认领）与 `foreign_beats()`（按 instance 统计别人的记录，只用于报告）；
B2 改成"不带 instance 的同名告警"；新增 `--blind-identity` 反证开关；
`EXPECT_NO_INSTANCE` / `SINCE` 两个模块级身份变量。`deploy/alertmanager/alertmanager.yml`：
心跳路由加 `instance=""`，并在注释里写清为什么要这一条。

## 2026-12-25（第一百三十七轮）：验证脚本不许替人杀进程

136 收尾时自己写下的那句 warn 成了这一轮：**"脚本会 `kill -9` 占 9099/9100 的监听进程"**。
本机不是 CI——那上面跑着的可能就是用户正开着的 `alert-sink` / `alert-forward` / `alert-escalate`。

### 为什么 kill -9 是错的

| 问题 | 后果 |
| --- | --- |
| 本机端口上可能是真在跑的进程 | 一句话打掉，日志里不提杀了谁，跑完还以为"是我起的" |
| 掩盖残留 | 上一步崩了留孤儿，下一步"清干净了"继续绿，孤儿账永远不出现在报告里 |
| 免责声明当设计 | 135/136 的文档写着"跑前确认那不是你的东西"——把风险留给人记住 |

而这个仓里早就有正确样板：`verify-alert-storm.py` 与 `verify-alert-blind.py` 一直是
"占用就 `SystemExit`，把 `lsof` 命令打给人，不杀"。这一轮不是发明新范式，是把样板铺开。

### 三层语义

| 场合 | 函数 | 行为 |
| --- | --- | --- |
| 起进程前 | `require_free(port, label)` | 被占就红，打印端口 + `lsof` 查询命令 |
| 收尾清理 | `wait_port_released(port, 6s)` | 只等释放；超时打 `[INFO]`，不杀也不红 |
| 自己上一轮留的进程 | `clear_own_guard(port)` | 只 kill pid 文件里记的、且**确实占着这个端口**的那个 |

收尾那条最容易写错：`stop_all()` / `stop_sinks()` 原来也调 `free_port`，直接改成"红"
会让正常跑完的脚本在收尾崩掉。杀只限 `PROCS` 里自己起的进程，端口释放靠等。

`clear_own_guard` 只出现在 `verify-alert-guard-liveness.py`（132）：它**故意**让 guard
留守——否则 `up` 翻 0，1 分钟后多一条 `YichenWatchdogGuardDown` 假告警。以前靠"下一个
脚本的 `free_port` 清掉"，现在收窄成"只认同一个 pid 文件里的那个进程"。

### 七处

`verify-chain-coverage.py`（9099/9100）、`verify-alert-escalation.py`（9100/9103/9113）、
`verify-alert-guard-liveness.py`（9100/9101）、`verify-alert-deadman.py`（9100/9101/9102）、
`verify-alert-channel-dead.py`（9100/假机器人）、`verify-alert-watchdog.py`（9101/落盘口）、
`verify-alert-span.py`（9100，内联在 `start_adapter()` 里）。

顺带：`verify-alert-deadman.py` 起 guard 前补了 `require_free(9101, …)`——9101 上如果是
132 留守的那一个，现在会红并指路 pid 文件，而不是等到 A1"守护进程起不来"再猜。

### 实测

| 项 | 结果 |
| --- | --- |
| 反证 A：占住 9099 跑 136 | `exit=1`，A1–C1 过后在 `require_free` 红，占位进程仍在 |
| 反证 B：占住 9103 跑 135 | `exit=1`，"端口 9103（升级进程）被占用"，占位进程仍在 |
| 反证 C：占 9101 + 假 pid 文件 | `clear_own_guard` 红，占位进程仍在 |
| 正路 D：pid 文件正确 | 杀掉自己上一轮留守的 guard，退出码 `-9`、端口释放 |
| 正路 1：135 九项 | **9 / 9**，1 分 21 秒 |
| 正路 2：136 六项 | **6 / 6**，1 分 52 秒，`CHECKS=6 PASS=6` |

反证 A 第一次没验成：Prometheus 没起，`D1` 预检先红，端口守卫根本没走到。教训写进
TESTING——反证要盯"红在哪一句"，不能只看退出码非 0。

### 本机按 CI 顺序预跑 44 → 45 → 46

改的是"端口被占怎么办"，最容易的回归是**后一个脚本被前一个留下的进程挡住**。所以趁没推，
按 CI 的次序连跑三遍：

| 第几步 | 脚本 | 结果 | 耗时 |
| --- | --- | --- | --- |
| 44 | `verify-alert-watchdog.py --yes` | **11 / 11** | 2 分 59 秒 |
| 45 | `verify-alert-deadman.py --yes` | **9 / 9** | 约 4 分半 |
| 46 | `verify-alert-guard-liveness.py --yes` | **9 / 9** | 约 3 分 40 秒 |

中间两次假红，都不是本轮改动引起的，但都值得记下来：

1. watchdog 的 `C2 心跳新鲜` 报"落后 `[49.7, 1798161189.0]` 秒"。第二条是 135 的反证探针
   （instance `escalation-probe-f1-…:9999`）——它当时用的是**真名** `YichenWatchdog`，于是
   经 `watchdog` receiver 落进了同一个落盘口 `/tmp/yichen-watchdog.jsonl`；它的 description
   里只有"f1 号探针"，被 `BEAT_NUM` 抠出一个 `1.0`，就成了落后 17.98 亿秒。CI 的次序里
   135 在第 48 步、44 在第 44 步，碰不到；只有本地连轴跑才会。
2. 紧跟着 `B2 AM 里有心跳` 报"查不到 `YichenWatchdog`"——刚重启的 AM 还没收到第一轮推送，
   而 B2 等的时间很短。再跑一次就是 11 / 11。

第 1 条是**验证脚本之间会互相污染**：watchdog 只按 `alertname` 认自己的心跳，不看 instance。
它和本轮的端口主题是两件事，本轮只记不改，留作下一轮。

### CI 验收

| 项 | 结果 |
| --- | --- |
| run | `51703356060`（head `30a817e`），**全绿，51:32** |
| verify | 8 步 / 73 秒 |
| A 业务链路 | 44 步 / 1045 秒 |
| B 调度·告警·故障注入 | 62 步 / 2993 秒 |
| 第 44 步 134 监控自己瞎了 | 244 秒 success |
| 第 45 步 131 watchdog（**本轮改**） | **168 秒** success |
| 第 46 步 132 deadman（**本轮改**） | 133 秒 success |
| 第 47 步 132 guard-liveness（**本轮改 `clear_own_guard`**） | **103 秒** success |
| 第 50 步 136 up 覆盖审计 | 88 秒 success |

三处改过的脚本在 CI 上都是"跑了才有的耗时"，不是几秒钟的假绿。顺带解释一处看着别扭的差：
deadman 默认 `--pause 190`，CI 却只花 133 秒——脚本里的等待是**上限**（`pause + 40`），
AM 在 `resolve_timeout` 一到就 resolve 了，不必等满；本机跑了近 4 分半，是本地挂着一堆历史
告警，判据要多等一会儿。同一件事两种耗时，不是异常。

## 2026-12-24（第一百三十六轮）：链路上还有哪一跳没人看

135 之后每一环都补过了。可"这条链上一共几个进程、每个都有谁在看"从来没被**逐个数过**。
这一轮先数，再补，再证。

### 数出来的洞

`prometheus.yml` 里 5 个 job，逐个对 up 规则：服务、Prometheus 自抓、guard、升级进程
都有，**`alert-forward` 没有**。它看着有——134 的 `YichenAlertChannelDead` 好像是看住它了。

其实那条规则看的是**渠道**，不是进程。判据 `now_seconds - last_success_seconds > 900`
成立的前提是进程还活着：两个数字里至少一个在动。适配器整个死掉时，Prometheus 抓不到
`/metrics`，两条时间序列**一起冻在死前那一刻**，差值恒等于死那一瞬（通常是 0）；5 分钟
后序列过期，规则连样本都没有。promtool 已经证过：喂 `now=1000x10`、`last=1000x10`，
`YichenAlertChannelDead` 的 `exp_alerts` 是空的。

**一个人的两个死法，是两套判据**：

| 坏法 | 进程 | 该看什么 | 之前 |
| --- | --- | --- | --- |
| 渠道哑了（机器人被踢 / token 过期 / 群解散） | 活着 | 两个时钟的差 | `YichenAlertChannelDead` ✅ |
| 进程没了（崩溃 / 被 kill / OOM / 部署失败） | 死了 | `up{job="alert-forward"} == 0` | **没有** ❌ |

### 补的规则刻意不带 bot

适配器死了，`alertmanager.yml` 里指向它的两个 receiver 一起死：`group-bot` →
`:9100/alert`、`group-bot-secondary` → `:9100/alert?channel=dingtalk`，**同一个主机端口**。
134 那条"换渠道喊"在这个场景里不再是换渠道，还是打同一台关机的机器——和 132 拒绝
"让 AM 报告 AM 挂了"是同一个错误。

所以 `YichenAlertForwardDown` 不带 `bot`，落到父 route 的 catch-all → `local-sink`
（`:9099`，`alert-sink.py`，独立进程）落盘。这是这条链上唯一一个不经过适配器也能留下
痕迹的出口。

### 六项与实测

`scripts/verify-chain-coverage.py`（6 项，本机 1 分 48 秒 @ 系统 `python3` 3.9 无 PyYAML；
最早一版 49 秒 / 首跑 1 分 55 秒，那两次数用的是装了 PyYAML 的沙箱解释器）：

| 项 | 断言 | 实测 |
| --- | --- | --- |
| A1 | `prometheus.yml` 解析出 5 个 job | `yichen-services`…`alert-escalate` |
| A2 | 5 条 up 规则覆盖 5 个 job | 逐条打印 alert→job |
| B1 | `alert-forward` 有 up 规则且**不带 bot** | 走 catch-all → local-sink |
| B2 | 覆盖 ∪ 白名单 == 全部 job，理由不许写空话 | 5 = 5 + 0，另有 2 个没被抓的进程写明理由 |
| C1 | 规则引用的 job 都真实存在 | 5 条，无指向空气 |
| D1 | **行为**：真起适配器 → `up=1` → 基线干净 → kill → `up=0` → `startsAt` 在 kill 之后的那条 `YichenAlertForwardDown` 落到 sink | 收到，`startsAt` 晚于 kill |

静态三条反证都真跑红：删规则（2/5）、带 `bot="true"`（4/5）、job 名拼错（2/5）。
D1 也真红过一次——因为它踩到了下面第一个坑。

### 两个坑

1. **改完 `rules.yml` 忘了让 Prometheus 重载**。D1 第一次红，日志一句 `up=0`、一句
   "没收到"，看着像规则写错，实际 Prometheus 里还挂着 24 条旧规则（本机没开
   `--web.enable-lifecycle`，要 `docker exec … kill -HUP 1`）。脚本因此加了预检：
   先查 `/api/v1/rules` 有没有这条规则，没有就几秒红并提示 HUP，不再干等 240 秒。
2. **Prometheus 刚重启时 `up` 是 `unknown` 不是 0**，规则没样本不响——15 秒空窗，认下。

### 第三个坑：验收步骤自己绿了，其实没跑

第一次推送（run `51561392021`，head `d8daf26`）整轮 49 分钟全绿，第 49 步也是 success。
可它只用了 **4 秒**——而这一步里 D1 要等 `for: 1m` 过去，本机最少也要 60 秒以上。

复现：系统 `python3`（3.9，没有 PyYAML）跑老版本脚本，**3.47 秒**就死在
`ModuleNotFoundError: No module named 'yaml'`，`exit=1`。CI 的 `python3` 与它同类，
沙箱那个恰好装了 PyYAML——**"本机能跑"这条经验在 CI 上直接失效**。

退出码为什么没红，实测摆在这里（同一段一跑就崩的代码）：

| 写法 | 结果 |
| --- | --- |
| `python3 … 2>&1 \| tee log`（老写法） | `exit=0`——崩了，步骤绿 |
| `python3 … > log 2>&1; rc=$?; cat log; exit $rc`（新写法） | `exit=7`——崩了就红 |

不再去追那个 shell 差异，直接改成不依赖 shell 语义。两项一起修：

1. **脚本零第三方依赖**：三个解析器改成文本解析（`job_name` 行、按缩进扫
   `rules.yml` 的组/规则/`labels.bot`、`exempt`/`unscraped` 段），`expr: |` 块标量单独处理
   （`YichenServiceDown` 就是 `label_replace` 套两层）。再用 PyYAML 作对照解析一遍：
   jobs 5 条、up 规则 5 条、coverage 全一致——正则版没解析出"看着对"的错数据。
2. **步骤断言自证串**：脚本正常跑完才打 `CHECKS=6 PASS=6`；CI 里
   `grep -qE "^CHECKS=6 PASS=6$"` 不匹配就红。耗时是间接证据，这一行是直接证据。

### 更阴的一层：它绿了，因为告警早就在响

改完去依赖后在本机跑一次，**26 秒就 6/6 绿**——`for: 1m` 根本没有过去。
原因：`YichenAlertForwardDown` 早在上一轮 kill 后就在 firing，AM 每 `group_interval`
重推一次，于是"sink 里出现过这个名字"成立。D1 证明的成了"它一直在响"。

判据因此收紧成两条：

- **基线必须干净**：起适配器 → `up=1` → 等 AM 里没有这条告警（`--wait-baseline 180`）。
  AM 读不到不算干净（`None != False`），宁可红。
- **只认这次 kill 引发的**：命中条目的 `startsAt` 必须 ≥ kill 时刻（-5 秒容差）。

改完实测 1 分 48 秒 6/6，`startsAt=2026-12-24T11:02:26.057Z` 在 kill 之后；
反证 `--wait-firing 5` → `exit=1`、`CHECKS=6 PASS=5`（31 秒）。

### 认下的边界

- `alert-sink.py` 自己死了没人知道（它是最后的落盘口，再往上加就是"观察者的观察者的
  观察者"）。`chain-coverage.yml` 的 `unscraped` 把它和 AM 列出来，写明理由，而不是装不存在。
- `up` 只说明"抓得到"，不说明"在干正事"——适配器活着但每轮 502 是 134 的账。

### CI

`integration-ops` 在「消息到了群里但没人管」之后新增第 50 步
「链路上每一跳都要有人看（up 覆盖审计 · 真 kill 一次）」（`timeout-minutes: 8`），
`timeout-minutes: 75 → 80`，诊断步骤日志清单加 sink 与适配器的两个日志。

B 开头另加一步「补 python3 的 PyYAML（老脚本要用）」（`sudo apt-get install python3-yaml`）：
runner 的 `python3` 没有这个包，`verify-scheduler-alerts` / `verify-metric-coverage` /
`verify-alert-label-coverage` 三个脚本在 CI 上一直是 0~2 秒"通过"，其实都崩在 `import yaml`。
退出码改成显式透传后它们会真红，所以先把包装上。136 自己的脚本零依赖，不靠这一步。

这一步同时是**写法样板**：16 处 `… 2>&1 | tee log` 全改成
`… > log 2>&1; rc=$?; cat log; exit $rc`（不再靠 shell 语义把退出码带出来），
136 这一步再加 `grep -qE "^CHECKS=6 PASS=6$"` 自证串断言。

### CI 验收（第二次推送）

run `51571728925`（head `2d852d7`）**全绿 51:51**：

| job | 耗时 | 步数 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 54 秒 | 8 |
| 集成验证 A · 业务链路 | 1092 秒 | 44 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 3020 秒 | 62（含 4 个 Post） |

关键一行：**「链路上每一跳都要有人看」第 50 步 88 秒 success**——第一次推送这一步是
**4 秒**，假绿。88 秒里包含等 `up=1`、等基线干净、kill、等 `up=0`、等 `for: 1m`，
与逻辑下限对得上；新增的「补 PyYAML」第 4 步 4 秒。

`timeout-minutes: 80`，实际用掉 50.3 分钟，余量 29 分钟。

## 2026-12-24（第一百三十五轮）：消息到了群里，但没人管

134 把最后一跳也接上了：渠道哑了会从另一条渠道喊。可"喊到了"和"有人管"之间，
还隔着一整件事——**群机器人没有 ack**。群里躺着一条 6 小时前的
`YichenServiceDown`，机器人在群里、渠道健康、链路全绿，就是没有一个人回一句"看到了"。

### 这一轮不是"再提醒一次"

`repeat_interval: 1h` 每小时把同一页再推一遍。推一百次也不会变成"另一个人来看一眼"——
它吵的是同一批人，而同一批人可以被静音。三个假解：

| 假解 | 为什么不行 |
| --- | --- |
| 把 `repeat_interval` 压到 5m | 更吵，吵的还是同一批人，只会更快被静音 |
| 让 AM 自己升级 | AM 没有升级概念：`inhibit_rules` 是抑制、`routes` 是静态匹配，都不看"持续多久" |
| 群里 @ 所有人 | 不看群的人 @ 也看不见，且这个手段会被用来关通知 |

### 真解：按时间升级，一次，恢复后清账

三条规矩，缺一条就退化成噪音：

1. **按时间不按次数**——判据是 `now - startsAt`（超过 600 秒），不是"推了几遍"；
2. **同一 fingerprint 只升级一次**——第二遍升级等于把升级本身变成噪音；
3. **恢复后清账**——再响是**新**的一次故障，应该能再升级一次。

`scripts/alert-escalate.py`：常驻 `:9103`，每 15 秒读一次 AM 的 `/api/v2/alerts`，
只取 `state=active`、排除探针（`YichenWatchdog` 与 `severity=none`），
指纹取全量标签排序 join，超时的打一条**换了文案**的告警到 `?channel=dingtalk`
（summary 前缀 `【升级】`，description 写"已经持续 N 分钟没有恢复，也没有人处理"）。

一个 phase 2 的账要记明白：升级走**另一条出口**，不是因为钉钉更好，而是因为
"同一条出口再发一遍"和 `repeat_interval` 没有区别。换出口至少换了设备通知。

### 九项

`scripts/verify-alert-escalation.py`（9 项，本机实测 1 分 29 秒，自起假机器人 9113 +
适配器 9100 + 升级进程 9103）：

| 项 | 断言 | 本机实测 |
| --- | --- | --- |
| A1 | `/metrics` 有 `tracked`/`sent_total`/`oldest_seconds`，且心跳与未来 `startsAt` 都不进跟踪 | `tracked=7`、`oldest=25162 秒` |
| A2 | Prometheus 抓到升级进程 | `up{job="alert-escalate"} == 1` |
| B1 | 11 分钟前的告警被升级，文案带升级标记 | 假机器人收到 1 条 |
| B2 | 又过两轮仍然只有 1 条 | 日志里该机器只有 1 条"已升级" |
| C1 | `endsAt` 到点后连续 3 轮见不到就清账 | `tracked` 里删掉 |
| C2 | 同一台机器再响能再升级 | 累计 2 条 |
| D1 | **反证**：2 分钟前的不升级 | 等 12 秒一条都没发 |
| E1 | 规则 `YichenAlertEscalatorDown` 在且 `bot="true"` | 24 条规则里找到 |
| F1 | **反证**：30 分钟前、`severity=critical` 的 `YichenWatchdog` 不升级 | 一条都没发 |

两条反证都真跑过红：`--after 60` 让 D1 红（8/9）；把 `PROBE_ALERTS` 清空让 F1 红（8/9）。

### 看门人自己也要被看

升级进程死了，故障持续多久都不会有人换一条路说一遍。新增第 9 组规则
`YichenAlertEscalatorDown`（`up{job="alert-escalate"} == 0`，`for: 1m`，`bot="true"`），
`prometheus.yml` 加 `job_name: alert-escalate` → `host.docker.internal:9103`。
判据取 `up` 而不是 `sent_total == 0`：发过 0 条恰恰说明一直没人需要升级，那不是故障。

### 这一轮踩到的坑（脚本自己假绿了三次）

1. **AM 不会把 active 的告警改回 resolved**。往 `/api/v2/alerts` POST 一个过去的
   `endsAt`，AM 返回 200，但条目仍是 `active`、`endsAt` 还是原来那个未来时刻。
   想让一条告警恢复，只能给它一个短的 `endsAt`，等它自己到点。原先的 `am_resolve()`
   靠这个假设写的，整段删掉。
2. **resolved 之后还要挂 1 分钟**（`resolve_timeout`）才从 `/api/v2/alerts` 消失，
   这期间推同 fingerprint 的新告警进不来。所以"再响一次"必须等它真消失（实测约 6 秒
   过期、10 秒内 GC，但 `resolve_timeout` 决定上限）。
3. **同 fingerprint 重新推入时 AM 保留旧 `startsAt`**，只更新 `endsAt`。验证用例的
   instance 因此必须每轮唯一（`RUN = time.time() % 100000` 拼进 instance），否则第二遍
   跑出来的升级会被适配器当成"同一页"去重跳过，C2 假红。
4. **升级文案按页投递，页里混着别的告警**。用"假机器人收到含本实例的请求条数"当计数，
   会把别人的升级算到这条头上（B2 因此假红过一次）。计数只能看升级进程日志里
   按 instance 打的"已升级"行——为此给日志补上了 instance。
5. **`inst()` 少写 `:9999`**：日志里当子串够用，和 AM/跟踪表的完整名字精确比较永远
   不相等，于是"它已经不在跟踪表里了"读一次假绿一次。这条直接导致 C1 绿、C2 红了两轮。
6. **`/status` 读失败返回空集合**，任何"它不在里面"的断言都会假绿。改成读不到返回
   `None`，判据要求"读到了且不在里面"。

### 顺手加固

`deploy/prometheus/metric-coverage.yml` 的 `declared_extra` 补进升级进程的 5 个指标
（`tracked`/`sent_total`/`oldest_seconds`/`polls_total`/`last_poll_success`）并各写一条
白名单理由——134 的教训是"线上有样本却没人看"，这次不等审计来抓。指标审计现为
声明 34 个（Java 21 + 脚本 13）、白名单 21 条。

### CI

`integration-ops` 在「投递成功不等于被看见」之后新增第 48 步
「消息到了群里但没人管（按时间升级 · 只升一次 · 恢复后清账）」（`timeout-minutes: 8`），
`timeout-minutes: 70 → 75`，诊断步骤的日志清单加 `alert-escalation.log` /
`yichen-escalation-esc.log` / `yichen-escalation-fwd.log`。

### CI 验收

run `51541647275`（`6551864`）整轮 **49 分 51 秒，全绿**，一次过：

| job | 结论 | 耗时 | 步数 |
| --- | --- | --- | --- |
| 格式 + 静态检查 + 单测 | success | 49 秒 | 8 |
| 集成验证 A · 业务链路 | success | 1081 秒（18 分 01 秒） | 44 |
| 集成验证 B · 调度 · 告警 · 故障注入 | success | 2927 秒（48 分 47 秒） | 60 |

新增的第 48 步「消息到了群里但没人管」在 GitHub 上跑 **73 秒**（本机 89 秒，
CI 的机器更快），排在 47 步之后、诊断步骤之前。第 24 步指标覆盖审计也随本轮
`declared_extra` 的 5 条新指标一次通过（声明 34 个，白名单 21 条）。

本轮没有返工：这是 133 以来第一次"功能改动 + 审计项 + 新 CI 步骤"一次性推上去就绿的
一轮，代价是本地把脚本自己的六次假绿全踩了一遍（上面那节）。

## 2026-12-24（第一百三十四轮）：投递成功 ≠ 被看见

133 之后链条是 `Prometheus → AM → 适配器 → 群`，guard 死了也有人喊。可这一串里
只有最后一跳是"人真的看见了"：适配器拿到 HTTP 200 只能说明 **webhook 收下了**。

机器人被踢出群、token 过期、群解散——这三种情况下适配器每次都 200，链路全绿，
群里一条都没有。前面 133 轮修的每一环都在这个盲区里：越修越绿，越绿越安心。

### 三个假解

| 假解 | 为什么不行 |
| --- | --- |
| 投递失败时让适配器自己推一条告警 | 它是坏通道的一部分，等于用坏通道报告通道坏（132 已拒绝过同款：不经 AM 报告 AM 挂了） |
| 定时 POST 一个 ping | 飞书没有幂等 ping；"ping 成功"也不等于"这条真告警能到" |
| 把 `sent`/`delivered` 暴露出来让人去看 | 指标是给规则用的，不是给人看的；没人看的指标等于没有 |

### 真解：按渠道记账，用另一条渠道喊

适配器新增四项按渠道分的指标：

```
yichen_alert_forward_delivery_total{channel,result}    投递次数（ok / fail）
yichen_alert_forward_last_success_seconds{channel}     最后一次真成功的时刻（从未成功为 0）
yichen_alert_forward_consecutive_failures{channel}     连续挂了几个
yichen_alert_forward_now_seconds{channel}              适配器自己的时钟
```

判据是**时刻**而不是次数：次数会被"偶尔成功一次"骗过去，时刻不会。它和 132 的
心跳评估时刻是同一种东西——一个会走的数字，不走就是渠道死了。

规则 `YichenAlertChannelDead`（`bot="cross"`）报出来，AM 把它路由到
`group-bot-secondary` → `http://host.docker.internal:9100/alert?channel=dingtalk`：
**绕开死掉的那个渠道**。`?channel=` 是适配器的投递参数（一个进程里两套账才记得住），
不是进程参数。钉钉也哑了＝没有出口，这是认下的边界。

### 十项

`scripts/verify-alert-channel-dead.py`（10 项，约 90 秒，自起假机器人 + 适配器）：

| 项 | 查什么 | 实测 |
| --- | --- | --- |
| A1 | 四组指标在、数值自洽（`0 ≤ last ≤ now`） | 起始 feishu=0 dingtalk=0 |
| A2 | Prometheus 抓到了适配器 | `up{job="alert-forward"} == 1` |
| B1 | 一页两渠道各 +1 | `ok{feishu}` 0→1、`ok{dingtalk}` 1→2 |
| B1b | `last_success` 记上时刻 | `1798088198.637`，不再是 0 |
| B2 | 飞书切坏（回 19021）只让飞书记账 | `fail{feishu}` +1，`ok{dingtalk}` 仍 +1 |
| B3 | `last_success{feishu}` 冻住 | 还是 `1798088198.637`，同时 dingtalk 还在走 |
| B4 | 规则在且 `bot="cross"` | 23 条规则里找到，标签对才会走钉钉那一路 |
| C1 | 恢复后归零 | `consecutive_failures{feishu}=0`、`last_success` 重新前进 |
| B5 | 跨通道兜底只走钉钉 | AM 200；钉钉 +1、飞书 +0，假机器人侧也如此 |
| D1 | 反证：不写 `?channel=` 两渠道都收 | feishu +1、dingtalk +1 |

### 反向证明脚本会红

把 `alertmanager.yml` 里 `group-bot-secondary` 的 URL 从
`.../alert?channel=dingtalk` 改回 `.../alert`，reload 后重跑：

```
[FAIL] B5 跨通道兜底只走钉钉 — AM=200，钉钉 +1、飞书 +1，假机器人侧 钉钉+1 飞书+1
9 / 10 通过
```

改回来再跑回到 10/10。所以 B5 真的是 `?channel=` 挡住的，不是飞书那会儿恰好坏了。

### 四个坑

- **AM 的 webhook `url` 读不出来**。`/api/v2/status` 里它是 `url: <secret>`——AM
  把整个 URL 当凭据藏了。所以"配置里有没有 `?channel=dingtalk`"没法静态验，
  只能行为验（发一条 `bot="cross"` 看飞书收不收）。静态那一半只验 route 与 matcher。
- **`generatorURL` 必须是合法 URI**。写成 `verify-alert-channel-dead` 被 AM 拒：
  `422 {"code":601,"message":"0.generatorURL in body must be of type uri"}`。
  改成 `http://127.0.0.1:9100/verify-alert-channel-dead` 才收。
- **秒级 `startsAt` 会让两页被当成同一页**。适配器的页指纹是
  `status + 每条 (alertname, startsAt)`，不看 annotations。用例每页都叫
  `YichenServiceDown`、`startsAt` 取 `timespec="seconds"`，同一秒发的 B1/B2 就撞成
  一页，而**去重跳过不记账**——表现是 B2 的失败计数一动不动。改成
  `isoformat()` 带微秒才拉开。
- **PromQL 的 `and` 返回左边那个样本**。原本写
  `last_success > 0 and now - last_success > 900`，规则确实响了，可文案里
  `{{ $value }}` 是 `last_success` 的绝对值（`99`），不是"落后了多少秒"。
  把差值挪到左边，`$value` 才是 901。同一个 `-` 还要求两侧**标签集完全一致**，
  所以 `now_seconds` 必须带 `channel`——不带就只能 `ignoring(channel)`，
  而那样结果里也就没有渠道名了。

### 审计认不得脚本写的指标

`verify-metric-coverage.py`（第 90 轮那步"每个指标都要有归宿"）只扫 Java 源码里的
`"yichen_xxx"` 字面量。这一轮 CI 在第 24 步红了：B 报 `yichen_watchdog_*` 四个
"线上有样本却没人看"，D 报 `yichen_alert_forward_last_success_seconds` 与
`..._now_seconds` "规则引用了不存在的指标名"——它们都是 Python 脚本在 `/metrics`
里现写的，Java 扫描永远看不见。

修法是给这份清单加一个 `declared_extra`：脚本写的指标也是"声明过的"，一并参与
A/B/D 的判定；同时把 7 个"不该单独设规则"的写进白名单并说明理由（次数只做取证、
`now_seconds` 只为做差、`gap/sent/state` 是 guard 的判据输入而不是给别人设规则的量）。
本地重跑：声明 29 个（Java 21 + 脚本 8）、白名单 16 条，六项全过。

### 顺带修掉 133 的偶发红

这一轮的 CI 里，3d69dae 那次在第 46 步（133 的 guard 自证）红了：A2 报
`beats_total=8.0、state{ok}=0.0`，D1 报 `state{alarm}=0.0`。原因不是产品，
是**读法**：两个用例都经 Prometheus 读 `yichen_watchdog_state`，而 scrape 15 秒一轮，
guard 的状态又是**瞬态**——AM 一直在推真心跳，灌一条陈旧心跳把它翻成 `alarm` 之后，
下一拍真心跳立刻把它翻回 `ok`。经 Prometheus 读，抓到的永远是上一轮的那个值。

改成直连 `GET :9101/metrics` 解析（A2 还加了 20 秒轮询）。本地重跑 9/9。
指标该在哪一层读，取决于它变化得有多快——这不是"测试不稳"，是测试问错了地方。

### promtool 那个时间窗

15 分钟不在脚本里等，由 `rules_test.yml` 第 31 组三个用例钉住：喂
`now=1000, last=99` → 901 响；`last=101` → 899 不响；`last=0` → 被 `> 0` 挡住。
`promtool check rules` 23 条、`test rules` 31 组全 SUCCESS。

踩到的第一版是拿 `time()` 做差：promtool 的时间轴从 0 起，`eval_time: 10m` 意味着
`time()=600`，而真实 `last_success` 是 1.7e9 量级，`time() - last_success > 900`
在 promtool 里**数学上不可能成立**。所以改成"本进程的 now - 本进程的 last_success"，
两侧都由用例自由喂值；顺带把容器与宿主的时钟漂移也躲掉了（126 那轮的老问题）。

### CI 验收

第一次推（`1d0d6a2`，run 51515514546）红在第 24 步「指标覆盖审计」——不是本轮的功能，
是审计只认 Java 源码里的指标名（见上一节）。补完 `declared_extra` 后推 `53daac5`：

| 项 | 结果 |
| --- | --- |
| run 51518647919 | **全绿**，05:33:11 → 06:22:05，48 分 54 秒 |
| 格式 + 静态 + 单测 | 8 步，约 50 秒 |
| 集成验证 A · 业务链路 | 44 步全绿 |
| 集成验证 B | **59 步**全绿；第 47 步（本轮新增）**13 秒** |
| 第 46 步（133 的 guard 自证） | 113 秒，直连读法修好后不再偶发红 |

第 47 步 13 秒比本地 29 秒快：本地 A2 要多等一轮 scrape、B5 要多等几秒 AM 的
`group_wait`，CI 上刚好赶上。这个脚本的快慢取决于两处轮询，不取决于投递本身。

## 2026-12-24（第一百三十三轮）：guard 自己挂了，谁去喊人

132 让一个"外人"坐在 :9101 上：上游（Prometheus / Alertmanager）死了，它绕过 AM
直接推群。可那个外人自己一死，链条 `Prometheus → AM → guard → 群` 就断在最后一跳，
群里一片安静——和 130 的状态一模一样。这一轮补的就是这一跳。

### 先排除那个看起来最对称的方案

最直觉的做法是"两个 guard 互看"：A 死了 B 喊。但 B 也得有人看，于是要么无限递归，
要么承认某处有个不受监控的观察者——只是把单点挪了个位置，没消掉。

真解不是找一个"永远活着"的观察者（不存在），而是让**两个方向互相作证**：

| 谁死了 | 谁喊 | 走哪条路 |
| --- | --- | --- |
| 上游（Prometheus / AM / 网络 / reload 把路由改哑） | guard（132） | **绕过 AM**，直接推 :9100 |
| guard 自己 | Prometheus（这一轮） | 抓不到它 `up=0` → AM → 群，正常通道 |

两条路刻意不重叠：guard 那条绕开 AM，Prometheus 这条走 AM。所以"AM 挂了"由 guard 兜，
"guard 挂了"由 AM 兜。

两边一起死（宿主机断电、Docker 整个没了）谁都不喊——这是这套方案**认下的边界**，
不是待修的缺陷：一个不能自证的观察者，只能从另一个方向来证；两个方向同时没了，
就没有第三个方向了。真要做到那一步，得有一个在机器之外的观察点（另一台机器、
或云上的心跳接收端），那是另一个量级的东西。

### 九项

`scripts/verify-alert-guard-liveness.py`（9 项，约 5 分钟，会真 kill 一次自己起的 guard）：

| 项 | 查什么 | 实测 |
| --- | --- | --- |
| A0 | `/metrics` 读得出来 | 四项指标都在（state / beats_total / gap_seconds / sent_total） |
| A1 | Prometheus 抓到了它 | `up{job="watchdog-guard"} == 1` |
| A2 | 指标是活的 | 灌一条 5 秒前的心跳后 `beats_total=1`、`state{state="ok"}=1` |
| B1 | 杀掉它 `up` 变 0 | 90 秒内 `up=0`（scrape 抓到的是连接被拒） |
| B2 | 规则响起来 | 200 秒内 `YichenWatchdogGuardDown` 进 firing（`up=0` 满 `for: 1m`） |
| B3 | AM 里**查得到** | AM 里 1 条——走的是正常通道，和 132 的 B3 正好相反 |
| B4 | 群里真收到 | 适配器日志有「死信守护进程没了」（`bot="true"` 走了 group-bot） |
| C1 | 拉回来就恢复 | 150 秒内 `up` 回 1、告警消失、适配器收到恢复 |
| D1 | 内建反证 | guard 正判 alarm 时 `up` 仍是 1、这条规则**不响** |

### 内建反证：拿错指标就会双喊

D1 构造的是"guard 活着、而且在报警"的状态：灌一条评估时刻是 300 秒前的心跳，
它的 `state{alarm}` 变 1，而 `up{job="watchdog-guard"}` 仍是 1。
于是：

```
up{job="watchdog-guard"} == 0              → 不响（人还在）        ✅ 这一轮用的
yichen_watchdog_state{state="alarm"} == 1  → 响（人在替你喊）      ❌ 会在它喊的时候再喊一次
```

这条反证不用改任何配置，它就是这个指标设计的取舍：**`state` 回答"它怎么想"，
`up` 回答"它在不在"**。报警要的是后者。

### 三个坑

- **PromQL 的 `== 0` 在 Python 里是假值**。第一版写成
  `wait_for(lambda: prom_one('up{job="x"} == 0'))`，Prometheus 老老实实返回一条值为 0
  的序列，Python 判 `0.0` 为假，于是 B1 一路等到超时变红——而 B2 却响了（说明 `up`
  真的变 0 过）。查询写 `up{job="x"}`，用 `== 0` 在 Python 侧比。
- **scrape 间隔 15 秒，指标不是实时的**。D1 灌完心跳 `sleep(4)` 就断言，读到的是上一轮
  抓的旧值，`state{alarm}=0`，看着像"灌了陈旧心跳它没进 alarm"。要等一轮抓取（最多 60 秒）。
- **这条判据在 Mac 上无法反向验证**。绑 `127.0.0.1` 起 guard，`curl 127.0.0.1:9101/metrics`
  是 200、Prometheus 的 `up` 也还是 1——因为 Docker Desktop 把 `host.docker.internal`
  转发到宿主 loopback。所以在本地，A1 无法证明"绑 loopback 会红"；能证明的是
  `curl http://<lan-ip>:9101/metrics` 的 000（132 那轮已实测）。这个差异只有
  Linux runner 上会真的暴露——132 的四次红就是它。

### 顺带把指标语义钉住

`yichen_watchdog_gap_seconds` 在 `starting` 阶段原本会输出"等了多久"（0.x 秒），
看着像"链路只落后 0 秒"。改成"没收到过心跳就报 `-1`"，并在 HELP 里写明。
指标名骗人比没有指标更糟。

### CI 验收（run 51499620350，提交 df058ff）

第一次（run 51491731751，提交 9474150）红在第 46 步，8/9——唯一红的是 B4：
「适配器日志里没有这条文案（日志长度 49）」。49 字节就是适配器刚起来的 banner：
它其实收到了，是 AM 的 `group_wait: 5s` 加投递重试让日志晚了十几秒才落；本地 9/9
只是时序刚好赶上。B4 原来读一次就判，改成 `wait_for` 轮询 90 秒，失败时报字节数。

顺带修掉一处"假事故"：脚本 `finally` 一 kill，`up` 立刻变 0，1 分钟后 Prometheus
会如实报一条 `YichenWatchdogGuardDown`——真规则、假事故，后面「停服务到群里看到
要多久」的基线里就凭空多一条无关告警。现在 `finally` 先 `stop_all()`，再以新会话
拉起一个留守 guard（`leave_guard()`，不进 `PROCS`），实测跑完 `up` 仍为 1。

| 项 | 实测 |
| --- | --- |
| 格式 + 静态检查 + 单测 | 52 秒，8 步 |
| 集成 A · 业务链路 | 1095 秒（18 分 15 秒），44 步 |
| 集成 B | **2850 秒（47 分 30 秒）**，58 步 |
| 第 45 步（132 的心跳） | 123 秒 |
| 第 46 步（本轮的 guard） | **103 秒** |
| 第 47 步（诊断 annotation） | skipped——没红就不贴现场 |

B 的 `timeout-minutes` 56 → 62：多了一个 2~5 分钟的步骤，余量留 14 分钟。

### 下一步

`Prometheus → AM → guard → 群` 和 `Prometheus → 群` 两条路现在互相覆盖了。剩下的是
**"两条路都通、但推出去的话没人看"**：适配器投递失败有补投（127 那一轮），可如果群
机器人被踢了、token 过期、群解散了，链路一路绿灯、消息全丢。下一步该问的是
"投递成功之后，谁确认它被看见了"——或者更诚实的版本：`sent` 和 `delivered` 的差。

动到的文件：`scripts/watchdog-guard.py`（新增 `/metrics`）、
`scripts/verify-alert-guard-liveness.py`（新增，9 项）、`deploy/prometheus/prometheus.yml`
（新增 job `watchdog-guard`）、`deploy/prometheus/rules.yml`（21 → 22 条）、
`deploy/prometheus/rules_test.yml`（29 → 30 组）、`README.md`、`docs/TESTING.md`。

## 2026-12-23（第一百三十二轮）：心跳断了，谁去喊人

131 把心跳发到了宿主机 :9101，但那一头挂着的是 `alert-sink.py`——一个**哑的落盘器**。
链路断了它只会安静地少写几行，没人知道。等于把死信接收端放在了死人手里。

这一轮让一个"外人"坐上去：`scripts/watchdog-guard.py`。

### 它做的只有两件事

1. 记下最后一次心跳里那个**评估时刻**（131 的成果），不是"最后一次收到的时间"。
2. 这个时刻超过 `--max-gap`（120 秒）不往前走，就**绕过 Alertmanager 和 Prometheus**，
   直接把一条 `YichenAlertPipelineDead` 推给群适配器（:9100）。

绕过是刻意的：这条通知存在的意义就是"告警链路断了"，再经 AM 转发等于让病人
自己开诊断书。B3 专门断言：AM 里查不到这条告警。

### 九项

| 项 | 查什么 | 实测 |
| --- | --- | --- |
| A1 | 守护进程起来了、判据是评估时刻 | 上限 120 秒、宽限 240 秒、绑 `0.0.0.0`，状态 `starting` |
| A0 | 从容器会来的那个地址敲得进来吗 | 从 `192.168.0.104:9101` 灌一条「5 秒前」，它收下、判 ok |
| A2 | AM 容器里够得着它吗 | `alertmanager` 容器内 `wget host.docker.internal:9101/status` 200 |
| A3 | AM 真的把心跳推来了 | 60 秒内 beats `2 → 3`，评估时刻 `1798072263.336`，gap **37.8 秒** |
| B1 | 暂停 Prometheus 后翻 alarm | 230 秒内，落后 **121.9 秒**（刚过上限） |
| B2 | 真的推到了群适配器 | guard 日志「已推群 firing」，适配器收到文案 |
| B3 | AM 里查不到这条 | **0 条**——确认没走告警链路 |
| C1 | 恢复后翻回 ok 并补 resolved | **12.0 秒**（unpause 后 AM 自己推回来的），日志有「已推群 resolved」 |
| D1 | 两种判据的分水岭 | 同一份心跳：默认判 **301.5 秒**、`--naive` 判 **1.4 秒** |

A0 和 A2 是第四次推红了以后才加的，加起来不到三十行，却是这一轮最值钱的两项：
A0 从**非 loopback** 地址灌心跳，A2 从**真的 Alertmanager 容器里**探一次。
只从 `127.0.0.1` 测的判据，在前面三轮里一直是绿的。

### 内建反证：D1

反证没有单独跑一遍，它被做成了脚本里的第 9 项——因为这里的"错法"太容易复现：

同一份心跳（到达时间是现在、注解里的评估时刻是 300 秒前）分别 POST 给两个 guard 实例：

```
默认判据（看评估时刻）：gap = 623.7 秒  →  alarm → 推群
--naive（只看有没有收到）：gap = 1.4 秒  →  ok    → 什么都不做
```

`--naive` 就是 130 和 131 两轮踩过的那个坑，原样搬进一个新组件里再踩一遍。
它跑在 :9102 上，吃的是同一份手造载荷——**两边唯一的差别只可能是判据**。
判据看 `gap` 而不只看 `state`：Prometheus 已经恢复，AM 每分钟还会推真心跳，
`state` 可能被刷回 `ok`，但那份手造载荷的 `gap` 骗不了人。

### 三个坑

- `--naive` 实例收不到真心跳（AM 只往 :9101 推），所以 D1 得自己喂一份。
  这反而更干净：同一份载荷喂两个端口，变量只有一个。
- 刚起来还没收到心跳时不能立刻喊，否则每次重启都报一次假警。加了 `--grace`，
  期间状态是 `starting` 而不是 `ok`——"还没看见"和"看见了且新鲜"必须分开。
  这个宽限最初给了 90 秒，第四次推红了以后提到 **240 秒**：90 秒在 CI 上不够 AM 送到第一拍，
  于是守护进程自己造了一条"链路死了"的假警报。
- 适配器 `--dry-run` 不真发，B2 只能靠日志断言（guard 的「已推群 firing」+ 适配器收到的文案）。
  这也是为什么文件里到处是"日志也是判据"——这条链路的产物本来就是一段话。
- 手造心跳的评估时刻要用 `{:.12e}` 而不是 `{:e}`：后者只有 6 位小数位，
  `1798072228` 会被写成 `1.798072e+09`，解析回来差 228 秒，**刚灌进去的"5 秒前"会被判成落后 244 秒**。
  这个精度坑一直藏在 D1 里没暴露——D1 只要求"落后 > 120 秒"，丢了 200 秒也照样过。

### 第一次推为什么红：阈值贴着噪声

第一次推送（run `51311281005`，head `4f2ecba`）第 45 步是真正的 `failure`，4 分 36 秒，
可 GitHub 的 annotation 只有一句 "Process completed with exit code 1."，job 日志匿名 403
拿不到。只能本地复现反推。

反推出来的是一个**真实缺陷，不是环境抖动**：当时阈值 90 秒、心跳 `repeat_interval: 1m`，
而 AM 重推的是它上一次 flush 的那份内容——**正常状态下心跳内容就落后 47~81 秒**。
90 的阈值留给正常状态的余量只有 9~43 秒，随便抖一下就误报；A3 判"正常时新鲜"同样
随时会红。本地复跑一次就撞上了：A3 落后 60.2 秒，下一轮 81.2 秒。

修法不是把数字往上调，而是把**噪声本身压小**：

- `alertmanager.yml` 的心跳路由 `repeat_interval: 1m → 15s`（`group_interval: 10s → 5s`）。
  死信检测的时间分辨率就是这个值，1 分钟一推意味着正常滞后就有一个周期那么长。
  压到 15 秒后实测推送间隔约 20 秒（AM 内部 tick 是 10 秒粒度）、内容滞后 26~81 秒。
  代价只是 :9101 每分钟多收三条——那里没有群、没有磁盘，只有一个守护进程。
- 阈值 90 → **120 秒**：实测最坏滞后 81 秒之上再留 39 秒。
- 暂停时长 100 → **190 秒**：阈值 120 加上最坏滞后 72，断了 190 秒必然越过判据
  （实测跨过 120 用了约 120 秒，`deadline = pause + 40` 仍有余量）。

顺带把 131 的 `verify-alert-watchdog.py` 里写死的「repeat_interval 1m」文案改掉，
`FRESH_MAX = 90` 的注释也从"repeat 60s + 半周期"改成"最坏滞后再留 20 秒"——
它现在只负责判"新鲜"，断链判定归这一轮的 guard。

**教训**：判据的阈值不能靠"看起来合理"，得先量出噪声的分布。这里噪声不是随机抖动，
是一个有固定周期的结构性滞后（AM 的 flush 缓存），它随 `repeat_interval` 线性变化。
先把周期压小，再定阈值，余量才是真的。

### 第二、三次推：反推错了两次

第二次（run `51323722404`，head `18ab718`）第 45 步 **231 秒**红，第三次
（run `51334471066`，head `e79e5ac`）**307 秒**红。两次都只能靠耗时反推，结论是
"≈ A 段 30 + B1 120 + C1 满额 75"，于是判定 `unpause` 后 75 秒没回到 `ok`，
把恢复等待从 75 秒加到 150 秒。第三次 307 − 231 = 76，正好等于这 75 秒的增量，
看起来像"证实了"。**其实证实的是一个错误模型**：C1 根本没跑到。

### 第四次推：先修观测，再修产品

第四次（run `51345421586`，head `0abd21f`）之前先做了一件事——**给判据装眼睛**。
job 日志匿名 403 拿不到，但 GitHub 的 check-run annotations 匿名可读，于是在
workflow 里加了一步 `if: failure()`，把脚本日志、guard 日志用
`tail -22 | tr '\n' '~' | cut -c1-3200` 打进 annotation。

这一步立刻付了账。第四次仍是第 45 步红，但 annotation 把现场写得很清楚：

```
[PASS] A1 守护进程起来了 — 判据=评估时刻，上限 120 秒，状态 starting
[FAIL] A2 心跳进了守护进程 — 200 秒只收到 0 条
[INFO] 心跳没进来，跳过 B/C/D
guard 日志：[guard] 已推群 firing：启动 90 秒还没收到任何心跳
```

**200 秒一条心跳都没进来**，而且 naive 实例（:9102）同样是 0 条。231 / 307 秒分别是
"A2 等满 200 秒 + 宽限期误报"和"再多一次暂停等待"，跟 C1 一点关系都没有。

### 根因：守护进程绑了 loopback

心跳是 Alertmanager **从容器里**推过来的，compose 给 AM 配的是
`host.docker.internal:host-gateway`。同一行配置，两个平台两个意思：

| 脚本 | 绑定 | Mac（Docker Desktop 转发到 loopback） | Linux runner（host-gateway = docker0 网关 172.17.0.1） |
| --- | --- | --- | --- |
| `alert-sink.py`（131 用） | `0.0.0.0` | 通 | 通 |
| `alert-forward.py` | `0.0.0.0` | 通 | 通 |
| `watchdog-guard.py`（132 新写） | `127.0.0.1` | **通** | **直接被拒** |

131 在 CI 里一直是绿的，就因为它的接收端绑 `0.0.0.0`；132 新写的这个绑了 loopback，
于是本地 9/9、流水线 0 条。反向证明在本地一次就做完：

```
bind=127.0.0.1  从 192.168.0.104 访问: HTTP=000（连接失败） | 从 127.0.0.1: HTTP=200
bind=0.0.0.0    从 192.168.0.104 访问: HTTP=200            | 从 127.0.0.1: HTTP=200
```

### 顺带修掉的两个真缺陷

- **宽限期太短**：`--grace` 90 → **240 秒**。90 秒内收不到第一拍就推「链路死了」——
  而"我刚起来、AM 首包还没到"和"链路断在我起来之前"在那一刻分不出来，
  这时候喊人就是拿误报冒充观测。文案也改了：`启动 N 秒仍没收到任何心跳（可能是断在它起来之前）`。
- **手造载荷的精度**：`"{:e}"` 只有 6 位小数位，`1798072228` 写成 `1.798072e+09`，
  解析回来差 228 秒——刚灌进去的"5 秒前"被判成落后 244.7 秒，A0 直接红。
  改用 `{:.12e}`。这个坑一直藏在 D1 里没暴露，因为 D1 只要求"落后 > 120 秒"。

### 判据也改了：站在对方会来的那一侧测

- **A0**（新增）：从宿主**非 loopback 地址**灌一条心跳，要求它收下并判 ok。
  绑 loopback 时这一项必红——判据第一次能自己发现这个错。
- **A2**（新增）：从**真的 Alertmanager 容器里** `wget host.docker.internal:9101/status`。
- **A3**：AM 真推心跳，等 60 秒（原 200 秒）——A0/A2 已经证明入口通，这里等的是 AM 的时序。
- **C1**：不再让 AM 的首包时序决定生死。先等 60 秒，等不到就自灌一条新鲜心跳，
  判据仍是"状态机翻回 ok + 日志有 resolved"。
- 给的宽限从 90 提到 240 秒，所以 A1 现在一并断言 `grace` 与 `bind`。

**教训**：一个只从 `127.0.0.1` 测的判据，测的是"我自己能不能连上自己"，不是
"对方能不能连上我"。这条链路两头在两个网络命名空间里，判据必须站在对方那一侧。
另外——**先修观测再修产品**：三次靠耗时反推，错了两次；装上 annotation 一次就定位了。

### CI 验收（run 51474422741 提交 a419003；补记 run 51482385761 提交 2d08383）

| | |
| --- | --- |
| 总时长 | **47 分 14 秒**（run `51474422741`）、**45 分 50 秒**（补记 run `51482385761`），两轮全绿 |
| 三个 job | 格式+静态+单测 success、集成 A 17 分钟 success、集成 B 45 分钟 success |
| 第 44 步 监控自己瞎了谁来喊（131） | 169 秒 success |
| **第 45 步 心跳断了谁去喊人（132）** | **126 秒 / 123 秒，两轮都 success** |
| 第 46 步 死信判据红了就贴现场 | `skipped`——绿了就不用贴 |

同一位置前四次的对照，把"是环境抖动还是缺陷"回答得很干脆：

| 次数 | head | 耗时 | 结论 |
| --- | --- | --- | --- |
| 1 | `4f2ecba` | 276 秒 | 阈值贴着噪声（真实缺陷） |
| 2 | `18ab718` | 231 秒 | A2 等满 200 秒 + 宽限误报 |
| 3 | `e79e5ac` | 307 秒 | 同上，多一次暂停等待（反推把它误判成 C1） |
| 4 | `0abd21f` | 约 250 秒 | annotation 拿到现场：200 秒 0 条心跳 |
| **5** | **`a419003`** | **126 秒** | **绑 0.0.0.0 后 A0/A2/A3 全过** |

126 秒 ≈ A 段（A0/A2/A3 共约 20 秒）+ B1 约 100 秒 + C1 约 12 秒。
耗时本身也成了判据：**它再涨回 200 秒以上，说明又有人在某个等待上白等**。

### 下一步

guard 自己挂了谁管？这是这个方案必然剩下的那个洞：现在链条是
`Prometheus → AM → guard → 群`，guard 一死，前面都还活着、群里一片安静——
和 130 的状态一模一样。真上线时这是"另一个团队的监控"，或者两个 guard 互看；
本地这套要演的话，得先有一个"不依赖任何被监控组件"的观察点。

动到的文件：`scripts/watchdog-guard.py`（守护进程，`--bind` 默认 `0.0.0.0`、`--grace` 240）、
`scripts/verify-alert-deadman.py`（9 项）、`deploy/alertmanager/alertmanager.yml`、
`scripts/verify-alert-watchdog.py`、`.github/workflows/build.yml`、`README.md`、
`docs/TESTING.md`。

## 2026-12-23（第一百三十一轮）：监控自己瞎了，谁来喊

130 是"Prometheus 停了，群里一个字都没有"。这一轮补它的下一句：
**那谁负责发现这件事。** 两个看起来都对的方案，都被实测打了一顿。

### 假解一：让 Prometheus 抓自己

给 `prometheus.yml` 加了一个 `job_name: prometheus` → `localhost:9090`，规则
`up{job="prometheus"} == 0`（`for: 2m`）。配置生效、`up` 等于 1，看着闭环了。

但规则是 Prometheus **自己**评估的。它一停，这条规则就没人跑——B 段实测：
暂停 105 秒后，Prometheus API 超时不可达，而 AM 里 `YichenPrometheusSelfDown` **0 条**。
自抓自评是循环依赖，D3 专门断言这一点。

### 假解二：发心跳

一条永远 firing 的 `YichenWatchdog`，单独路由到宿主机 :9101、`repeat_interval` 压到
1 分钟，外部"超过 N 分钟没心跳"就算链路断了。这是标准做法。

问题是**光数心跳会被骗**：AM 手里攥着这条告警，Prometheus 停了它照样按
`repeat_interval` 拿缓存重推。实测停止后 14:38:01、14:39:01 两条心跳一条不少。

| 时刻 | 心跳 | 实际 |
| --- | --- | --- |
| 正常 | 每 70 秒一条（repeat 60s + group_interval 10s） | 上游在评估 |
| Prometheus 暂停 105 秒 | **仍然一条不少** | AM 在念旧 |
| 看心跳内容 | 注解里的评估时刻**冻住不动** | 只有这个数字说真话 |

### 真解：心跳里得带一个会走的数字

规则从 `vector(1)` 改成 `timestamp(vector(1))`，注解里 `{{ $value }}` 就是这次评估的
时刻（webhook 载荷里没有 `value` 字段，只有注解能带出来）。

- 正常：到达时落后 7.7 ~ 52.7 秒（AM 重推的是它上一次 flush 的那份内容，
  所以常态就差半个周期——这本身已经说明"有没有心跳"毫无信息量）。
- 暂停 105 秒：三条心跳的注解时刻全停在 `1798008633.336`，落后 **133.9 秒**。

### 十一项

| 项 | 查什么 | 实测 |
| --- | --- | --- |
| A1 | 配置层有自抓的 job | `job_name: prometheus → localhost:9090` |
| A2 | 两条规则都在、心跳 expr 是 `timestamp(vector(1))` | 注解带 `$value` |
| B1 | 运行态自抓真的通了 | `up{job="prometheus"} = 1` |
| B2 | AM 里有心跳 | 1 条，`active` |
| C1 | 心跳真的按周期来 | 2 条，间隔 **70.0 秒** |
| C2 | 心跳内容新鲜 | 落后 7.7 / 12.7 秒（上限 90） |
| C3 | 群里不刷屏 | 本地接收端 0 条（catch-all 已排除它） |
| D1 | 暂停期间心跳照来 | 105 秒内又 2 条——不存在断流 |
| D2 | 只有时刻能揭穿 | 三条的注解时刻全停在同一点，落后 133.9 秒 |
| D3 | 自抓自评救不了自己 | API 超时、AM 里 `YichenPrometheusSelfDown` 0 条 |
| E1 | 恢复后时刻重新走 | 100 秒内新鲜心跳，落后 7.7 秒 |

### 反证：把心跳退回 `vector(1)`

只改一处（`expr: timestamp(vector(1))` → `vector(1)`，注解去掉 `$value`），
`kill -HUP` 后重跑：

```
A2 规则不完整（expr='vector(1)'，注解没有 $value）      ← 红
C2 注解里拿不到评估时刻                                  ← 红
D2 拿不到时刻，暂停 105 秒也没法判定                     ← 红
E1 恢复后同样没东西可判                                  ← 红
7 / 11 通过
```

B1/B2/C1/C3/D1/D3 全绿——**心跳照来、自抓照通、群里照静**，一切看起来正常。
这就是这一轮真正扎人的地方：假解不是"不工作"，它工作得很好，只是分不出生死。

配置文件已按字节还原（`/tmp/rules-before-flip.yml` → `rules.yml`），`kill -HUP` 后
最后一遍 11/11 全绿。

### 三个坑

- 阈值别按"评估 15 秒"定。第一版把新鲜度上限写成 40 秒，直接红了：正常状态实测
  落后 52.7 秒——AM 重推的是上一次 flush 的内容，不是最新那份。改成 90 秒
  （repeat 60s + 半周期），并把这一点写进注释：常态就差一分钟，别指望靠"有没有"判活。
- 新规则忘了带 `application`：`verify-alert-rules.sh` 逐条拦（它是分组键之一，缺了会落进
  `application=""` 那一页）。心跳本来不进群，但标签口径不例外，补了
  `application: yichen-monitoring`；顺手把"`labels` 里显式写了 `application` 也算"写进判据
  ——不是所有规则都靠聚合函数带标签。
- `YichenWatchdog` 永远 firing，promtool 里写不出"不触发"的用例，
  `verify-alert-rule-test-coverage.py` 的"每条规则至少两处断言"必然红。
  加了一个 `ALWAYS_FIRING` 白名单（只有它），并在逐条清单里标 `(永真)`——
  豁免要写在明面上，不能靠调低门槛。

### 下一步

心跳现在能证明"链路还活着"。下一个空白：**心跳断了之后谁通知人**。
现在得有人（或某个外部脚本）盯着 :9101，本地这套里没有这个东西——
真上线时这是另一个团队的监控，或者一个定期打卡的服务。

动到的文件：`scripts/verify-alert-watchdog.py`（新增）、
`scripts/verify-alert-rule-test-coverage.py`（永真心跳豁免）、
`deploy/prometheus/prometheus.yml`（自抓）、`deploy/prometheus/rules.yml`（两条元监控规则）、
`deploy/prometheus/rules_test.yml`（+2 组）、`deploy/alertmanager/alertmanager.yml`
（watchdog 路由 + receiver，catch-all 排除心跳）、`.github/workflows/build.yml`、
`README.md`、`docs/TESTING.md`。

### CI 验收（run 51275982981，提交 60a45bb）

全绿，**45 分 23 秒**（07:26:56 → 08:12:19）。三个 job：1.1 / 17.9 / 43.5 分钟。
新步骤在 B 的第 44 位（监控盲区之后、规则评估耗时之前），**252 秒**——
本地 6 分钟，CI 4 分 12 秒，差的是一段心跳等待的相位。

**第一次推是红的**（run 51273307450），红在第 13 位「告警规则与路由」，不是新脚本：
`verify-alert-rules.sh` 逐条查"每条规则都带 application"，而心跳没带——
它不进群（catch-all 已排除），但分组键里有 `application`，缺了会落进 `application=""`
那一页。补 `application: yichen-monitoring` 后这一项过，其余步骤跟着一起绿。
这条守护脚本是七十九轮前写的，这次正好逮住了新写的规则。

代价：B 从 41 分涨到 43.5 分，全程 41 分 34 秒 → 45 分 23 秒。
两轮都在"真停一次 Prometheus"上花钱（盲区 259 秒 + 心跳 252 秒），合计约 8.5 分钟。

## 2026-12-23（第一百三十轮）：监控自己瞎了，群里一个字都没有

129 数的是「一次故障群里响几条」。这一轮问它的反面：**Prometheus 停掉的那两分钟，
群里收到什么**。

我原本以为会是「假恢复」——AM 手里的告警 `endsAt` 一到，就替我们宣布"已修复"。
实测不是。停掉 Prometheus 130 秒，AM 里那条告警**仍然 `active`**，接收端一条
`resolved` 都没收到。原因是 Prometheus 发出的告警自带 `endsAt`，它一停，没人再推、
也没人发 `resolved`；AM 只是把这条告警原样挂着，`endsAt` 过了也什么也不做。

所以真实的盲区是**静默**：

| 时刻 | 群里 | 实际 |
| --- | --- | --- |
| user-service 被暂停 | 「user-service 已下线」 | 真挂 |
| Prometheus 被停 110 秒 | **什么也没有** | 没人在看 |
| Prometheus 回来 | **什么也没有** | 还是同一条，`active` |

值班的人看到一条"还没恢复"的告警，看起来一切正常——而这条告警之所以还挂着，
恰恰因为监控已经停了：它既不会被确认，也不会被解除。

### 七项

| 项 | 查什么 | 实测 |
| --- | --- | --- |
| A1 | 真规则闭环：pause user-service → AM 里 active | for 60 + 评估 15，约 90 秒 |
| B1 | 停 Prometheus 110 秒后仍是 active | 不消失、不报恢复 |
| B2 | 这段时间接收端共几条 | **1 条**（还是那条下线通知） |
| C1 | 同一时刻 user-service 仍暂停 | 服务真挂着 |
| D1 | `/-/ready` 在停住期间超时 | 监控真的瞎了 |
| D2 | 回来之后是否产生新消息 | 仍是同一条，**新增 0 条** |
| E1 | 全程这个 instance 的消息序列 | `firing`（下线一条、恢复零条、重报零条） |

### 反证：`--flip`，监控瞎着的时候把服务修好

这一步是这一轮真正扎人的地方。B 段结束时 `unpause user-service`（服务已恢复），
再等 45 秒：

```
F1 服务已恢复 45s，AM 里仍是 active、群里还是 1 条   →  通过（假阳性成立）
D2 回来之后那条变成 absent、新增 0 条                →  红
E1 全程 2 条：firing → resolved                      →  红
```

也就是说：**服务早就好了，群里那条「已下线」会一直挂到 Prometheus 回来**。
`resolved` 只可能由 Prometheus 发——它瞎着，就没人能宣布恢复。
反证模式下多出来的这两项红，正是"沉默"的代价：不是误报，是**晚了至少 45 秒才知道**。

### 两个坑

- 接收端冷启动时 Alertmanager 会重放上次没投递成功的通知。第一版没处理，
  把上次实验的 `resolved` 算进了"这一次有消息"，B2 直接假红。现在起完接收端先等
  15 秒、清空落盘再记基线。
- 别拿 `endsAt` 当判据：AM 对 `active` 的告警会把 `endsAt` 一直推在未来
  （停 110 秒后读到的仍是 `now + 90s`），"它过期了却还挂着"这条路永远走不到。
  改成直接证明"监控真的瞎了"：`/-/ready` 超时。

### 下一步

这一轮证明的是"监控瞎了没人知道"。要补的是**一条盯着监控自己的告警**：
Prometheus 抓不到自己、或者 AM 连续 N 分钟没收到任何告警，都应该有人喊。

动到的文件：`scripts/verify-alert-blind.py`（新增）、`.github/workflows/build.yml`、
`README.md`、`docs/TESTING.md`。

### CI 验收（run 51258015643，提交 f62abc3）

全绿，41 分 34 秒（05:38:05 → 06:19:39）。三个 job 分别 1.1 / 17.4 / 39.6 分钟。

新步骤在 B 的第 43 位（一次故障风暴之后、规则评估耗时之前），**259 秒**——
本地跑 4 分钟出头，CI 基本同速：这一轮的耗时是被 `sleep` 定的（for 60 + 评估 15
等到 firing、再停 110 秒、再等 45 秒看恢复），跟机器快慢无关，`timeout-minutes: 8`
留了一倍余量。前后两步仍在原位：风暴 23 秒、规则评估 0 秒，说明这个"会停掉
Prometheus 两分钟"的步骤没把后面的只读检查带歪——跑完 `unpause` 由 `finally` 兜底，
`docker inspect` 里两个容器都是 `false`。

顺带记一笔代价：B 从 37 分 10 秒涨到 39.6 分，全程从 37 分涨到 41 分 34 秒。
这是"真停一次监控"的价钱，省不掉——不真停，就测不出静默。

## 2026-12-23（第一百二十九轮）：一次故障，群里到底响几条

127 把"停服务到群里看到"拆成四段，128 补上"Prometheus 自己算规则"那一段。
两笔账都只有**一条**告警。真实故障不长这样：网关一挂，5xx、积压、下游超时
会一起冒出来；七台机器一起抖，就是几十条。

这一轮不再"讲道理"，直接往 Alertmanager 里塞三十条，数群里响几声。

### 分组细：三十条告警 → 三十条消息

三个分组键（`alertname` / `application` / `instance`）都不一样时：

| 项 | 实测 |
| --- | --- |
| Alertmanager 里的组 | 30 个 |
| 接收端落盘 | 30 次（一组一次推送，没有跨请求合并） |
| 适配器投递 | 30 次 → **群里 30 条消息** |
| 注入到第一条落盘 | **10.1 秒**（group_wait 10s + 子路由 5s） |

运维半夜被叫醒三十次的来源就是这张表：**告警条数就是消息条数**，没有谁在中间合并。

### 分组粗：三十条挤一条，但只看得见二十条

三个分组键全相同时（只有 `run` 不同）：

| 项 | 实测 |
| --- | --- |
| Alertmanager 里的组 | 1 个 |
| 接收端落盘 | 1 次（30 条一次推送） |
| 适配器渲染 | **4012 字符**（上限 4500），展开 20 条 |
| 另外 10 条 | 只剩一句「还有 10 条未展开（本页共 30 条）」 |

也就是说：**默认 4500 字符的预算，一组三十条只能装下二十条**。少掉的十条不是没了，
是变成一行字——看得见"少了"，但看不见"少了什么"。

这才是分组真正的两难：细到一条一个组，群里吵；粗到一个组，内容装不下。
没有配置能让三边都满意，能做的是**把丢的部分写出来、并且别丢一半以上**——
D3 就是按这两条断言的（`本页共 N 条` 必须等于真实条数，丢失比例 ≤ 50%）。

### 两组反证

**一、把 `group_by` 收紧到只剩 `alertname`**（三键 → 一键，`POST /-/reload` 后生效）：

```
A1 6 个组                              ← 红（30 → 6）
A2 落盘 12 次                          ← 红（6 组 × 2 个 receiver）
B1/C1 适配器收到/投递 20 次             ← 红（远不到 30）
```

三十条告警，改一个分组键，群里的消息就从三十条掉到个位数——**消息条数由 group_by 决定，
不由告警条数决定**。反证跑完按字节还原，`git status --porcelain deploy/alertmanager/` 干净，
`/api/v2/status` 的生效配置回到三个键。

**二、把适配器的字符预算压到 1200**（`--fwd-args '--max-chars 1200'`）：

```
D3 AM 推来 30 条，这一页展开 5 条（另有 25 条未展开，本页共 30 条）  ← 红（丢 83%）
```

预算一紧，先丢内容：三十条里只看得见五条。这一项红得正是地方——"省消息"的代价
全落在内容上，而内容丢了没人会来通知你。

### 一个坑

第一版按"组内第一条告警的 `run` 标签"认批次，结果 D 段永远数到 0：真实告警
（本地没起的服务）会混进同一个 payload，排在前面。改成"任意一条匹配"才稳。
另外 `/api/v2/alerts/groups` 里同一个组按 receiver 各出现一次、`receivers` 字段恒为
`null`，不去重会把一条告警数成两条。

动到的文件：`scripts/verify-alert-storm.py`（新增）、`.github/workflows/build.yml`、
`README.md`、`docs/TESTING.md`。

### CI 验收（run 51240200061，提交 da2dce2）

全绿，37 分 10 秒（03:42:54 → 04:20:04）。新步骤在 B 的第 42 位（Redis 之后、
规则评估耗时之前），**23 秒**。比本地快一半——CI 里七个服务都在跑，没有本地那些
"真在响的告警"来抢基线。

B 现在 49 步（含 setup / 收尾），最后一个测试步骤仍是「停服务到群里看到要多久」（130 秒）。

纯文档补记那条（`9f4fcd8`，run `51246372207`）也全绿，36 分 28 秒（04:22:52 → 04:59:20）。

## 2026-12-23（第一百二十八轮）：规则写得贵，告警就来得晚——这段没人量过

127 把"停服务到群里看到"拆成 scrape / for / group_wait 三段，加起来 100 秒。
但那段账里漏了一段：**Prometheus 自己算这 19 条规则也要时间**。

规则是按 group 串行评估的。一条 `expr` 写得贵（大范围 `count_over_time`、
对 `__name__=~".+"` 做聚合），它会把整组卡住；整组卡住，下一轮评估就推迟；
下一轮推迟，`for` 的计时起点也跟着推迟——账本上算的 100 秒就不作数了。

实测当前是 5.06 毫秒：

| group | 条数 | 评估耗时 | 单条均 |
| --- | --- | --- | --- |
| yichen-api-quality | 5 | 1.69ms | 0.34ms |
| yichen-refund-query | 4 | 1.07ms | 0.27ms |
| yichen-service-availability | 1 | 0.92ms | 0.92ms |
| yichen-business-backlog | 5 | 0.59ms | 0.12ms |
| yichen-query-job-gate | 2 | 0.49ms | 0.24ms |
| yichen-scheduler-liveness | 2 | 0.30ms | 0.15ms |
| **合计** | **19** | **5.06ms** | — |

占 `evaluation_interval: 15s` 的 **0.034%**——可以忽略，但现在"可以忽略"是有数字、
有上限、会变红的。

### 五项

| 项 | 查什么 |
| --- | --- |
| A1/A2 | 运行中的组名、每组规则数与 `rules.yml` 一致 |
| B | 每组 ≤ 50ms |
| C | 最贵那组单条平均 ≤ 15ms |
| D1/D2 | 合计 ≤ 100ms，且 ≤ 评估周期的 5% |
| E1/E2 | `/metrics` 的 `prometheus_rule_group_last_duration_seconds` 与 API 的 `evaluationTime` 组名一致、比值 0.1~10 |

A2 顺手把"改完配置忘了 reload"也管住了：规则文件改了、Prometheus 还在跑旧规则时，
运行态条数与配置条数对不上，这一项立刻红。

### 两组反证

**一、塞 5 条昂贵规则**（`sum by (__name__, instance, job) (count_over_time({__name__=~".+"}[1d]))`）：

```
B 最贵 probe-eval-cost 348.92ms（上限 50ms）        ← 红
C 最贵 probe-eval-cost 单条均 69.78ms（上限 15ms）   ← 红
D1 合计 352.77ms（上限 100ms）                      ← 红
D2 占评估周期 2.352%（上限 5%）                      ← 仍然绿
```

D2 绿而 D1 红，正说明两个阈值在看不同的事：352ms 对 15 秒的周期还能忍（2.3%），
但对"一次评估该在几十毫秒内算完"这件事已经不可接受了。两个都要有。

**二、改完不 reload**：往 `yichen-scheduler-liveness` 里加一条规则、不 `kill -HUP`：

```
A2 条数不符：[('yichen-scheduler-liveness', 2, 3)]  ← 红
```

运行态 2 条、配置 3 条——这正是"我改了啊"和"线上没生效"之间那道缝。

反证跑完都按字节还原，`git status --porcelain deploy/prometheus/` 干净，
Prometheus 里恢复成 6 组 19 条。

动到的文件：`scripts/verify-alert-eval-cost.py`（新增）、`.github/workflows/build.yml`、
`README.md`、`docs/TESTING.md`。

### CI 验收（run 51223308351，提交 5967123）

全绿，36 分 27 秒（01:57:21 → 02:33:48）。新步骤在 B 的第 42 位，**耗时 0 秒**
（本地 0.23 秒）——它只是读 API 和 `/metrics`，不该在 CI 里占时间。

顺手把「停服务到群里看到要多久」挪到了最后一个测试步骤（第 46 位、120 秒）。
理由：那一步会把 user-service `docker pause` 两分钟，后面还有脚本要 curl 服务时
就撞在上面。挪到最后，它 pause 期间没有别人在跑。

有一件事要记：上一轮那条纯文档补记的 run（`51218637301`，head `667beab`）
卡在第 22 步「库存对账的定时任务」45 分钟没动——那一步写着 `timeout-minutes: 6`，
超时没生效说明是 runner 侧僵死，不是脚本的事。它被本次推送按 `cancel-in-progress`
取消了；`3fe6669` 那轮的 run `51212032387` 已经全绿，127 的结论不受影响。

纯文档补记那条（`964d4d6`，run `51229904464`）也全绿，36 分 57 秒（02:37:51 → 03:14:48）。

## 2026-12-23（第一百二十七轮）：报警要 100 秒才到群里，这 100 秒花在哪

值班只会说"报警太慢"，没人会说慢在哪一段。而这条链路是四段串起来的，
每段都由一个配置数字决定：

    scrape 15s  →  eval 15s + for 60s  →  group_wait 10s  →  webhook <1s

把 user-service `docker pause` 掉，按秒轮询三个观测点（Prometheus 的 `up`、
Alertmanager 的告警、接收端的落盘），实测：

| 段 | 实测 | 对应的配置 |
| --- | --- | --- |
| 停服务 → `up=0` 可见 | **+20.4s** | `scrape_interval: 15s` |
| `up=0` → AM 里 firing | **+73.2s** | `for: 1m` + `evaluation_interval: 15s` |
| AM firing → 落盘 | **+9.8s** | `group_wait: 10s` |
| 端到端 | **103.5s** | 四段之和 100s |
| 恢复 → AM 里消失 | **+5.1s** | `resolve_timeout: 1m`（没等满，序列一消失就 resolve） |
| 恢复 → 落盘收到 resolved | **+24.8s** | 同上 + 30s 的 `group_interval` |

结论很直白：**100 秒里 60 秒是 `for`、15 秒是抓取、10 秒是攒一页**，
适配器自己是毫秒级。想让值班更快看到，只有一个旋钮值得拧——`for`。

### 六项

| 项 | 查什么 |
| --- | --- |
| A | 从三份配置读出 scrape/eval/for/group_wait/resolve_timeout，且 `for` ≤ 120s |
| B | 停 → `up=0` 可见 ≈ scrape_interval |
| C | `up=0` → AM firing ≈ for + eval |
| D | AM firing → 落盘 ≈ group_wait |
| E | 端到端 ≤ **150 秒硬上限** |
| F | 恢复 → AM 消失 ≤ resolve_timeout，且落盘收到 resolved |

### 一条必须补上的硬上限

第一版只有"每段 ≈ 配置"的相对对账。拿 `for: 5m` 反证时它**几乎全绿**——
因为所有上限都从配置里读，配置调慢了，账本跟着调慢，自洽得毫无破绽。
可值班的人还是要等五分钟。

所以加了 `E2E_BUDGET = 150`：C 的等待上限取 `min(for + eval + 40, 150)`，
D/F2 的等待上限跟着剩余预算走（预算耗尽就立刻判红，不再死等）。
相对对账管"配置说的和实际做的一致"，硬上限管"这个一致是不是人能接受的"。

### 开发时翻的车（值得记）

第一版判"AM 里还在响"用的是 `status.state == "firing"`。AM v2 的 `state`
只有 `unprocessed / active / suppressed`——**没有 firing**。后果是：

- C 项等到超时判红（看起来像"链路慢了"）；
- F1 因为"查不到就等于没了"，`+0.0s` **假通过**。

一个错的判据，一边造成假红、一边造成假绿，而两者指向完全相反的结论。

### 反证

`for: 1m` → `for: 5m`（原地写 + `kill -HUP 1`），重跑：

```
A for = 300s（预期 0~120）              ← 红
C AM 在 150.1s 内没出现 firing          ← 红
D 落盘在 3.0s 内没出现                   ← 红（连带）
E 端到端 174.1s（硬上限 150s）           ← 红
F2 落盘 3.0s 内没收到 resolved           ← 红（从没响过，就没有恢复）
```

5 项红，脚本 3 分钟收工（不短路的话要拖到 5 分钟）。还原后 6/6 全绿，
`git status --porcelain deploy/prometheus/` 干净、Prometheus 里 `for: 60` 已生效。

动到的文件：`scripts/verify-alert-latency-budget.py`（新增）、
`.github/workflows/build.yml`（放在 `integration-ops` 最后一步）、`README.md`、`docs/TESTING.md`。

### CI 验收（run 51212032387，提交 3fe6669）

`verify` 8 步 51 秒、`integration-business` 44 步 17 分 56 秒、`integration-ops` **51 步 34 分 30 秒**，
整轮 **34 分 32 秒**，全绿。

新步骤「停服务到群里看到要多久」在第 42 位，**121 秒**——比本地那几次（103~110 秒）
略长，因为 CI 里 `pause` 之后第一个 `up=0` 要多等一次抓取。它占了整轮时间的三分之一，
但换来的是"每一段都有实测秒数"这件事；真出问题时，日志里那四行数字比任何推测都直接。

放在 `integration-ops` 最后一步是有意的：它会 pause `user-service` 两分钟，
虽然 `finally` 一定 unpause、`if: always()` 也在，但不该让别的用例在旁边
看着一个"莫名其妙停了"的服务。

## 2026-12-23（第一百二十六轮）：接收端只涨不跌，先撑死的是它自己

`scripts/alert-sink.py` 从第 21 轮开始就把每一条 webhook 追加进 `/tmp/yichen-alerts.jsonl`，
只追加、不清理、没有上限。本地它能连着跑几天，`/tmp` 写满那一刻：

1. 先挂的是接收端自己（写不进去 → 异常 → 进程没了）；
2. Alertmanager 的重试还在继续，退避 10 次之后按 `group_interval` 每 30 秒再试；
3. 重试窗口一过，那条告警才真的没了——而这时所有人的注意力都在"为什么没收到告警"上，
   没人会想到"接收端被自己的日志撑死了"。

所以落盘要轮转。不是为了整洁，是为了让证据链本身不要成为故障源。

### 六项

| 项 | 查什么 | 结果 |
| --- | --- | --- |
| A1/A2 | 默认 8MB、留 1 份历史 | 8000000 字节 / 1 份 |
| A3 | `--max-bytes 0` 明确关闭轮转 | 60 条只一个文件、无 `.1` |
| B1/B2 | 到上限就滚成 `.1`，单文件不超上限 | 4 个分片，最大 2007 字节（上限 2048） |
| C1/C2 | 轮转不丢：分片行数之和 == 发出条数、每行都是完整 JSON | 30/30，坏行 0 |
| D1 | 份数受 `--keep` 限制 | keep=1 时只有 `.1`，不会长出 `.2` |
| E1/E2 | 轮转之后还能用 | GET 仍指同一个 out，新记录进当前文件 |
| F1 | 20 个并发 POST | 20 行，没有半行 |

判据用"现有大小 + 这一行"而不是"写完再判断"：后者会让某一篇超出上限整整一条记录的长度，
而那条恰好可能是最长的那页告警。

### 三组反证（都是 `alert-sink.py` 的临时副本，`--sink` 指过去，跑完即删）

| 改法 | 结果 | 说明 |
| --- | --- | --- |
| 去掉上限判断 | 3 项红（B1/B2/D1） | 单文件涨到 6670 字节，永远不滚 |
| 轮转时直接清空而不改名 | 4 项红（B1/C1/D1/F1） | 30 条只剩 3 行——历史被自己抹掉 |
| `rotate` 里 `keep = max(keep, 3)` | **只有 D1 红** | `--keep 1` 长出 `.2` `.3`，参数被静默忽略 |

第三行是最难自证的一条：它不丢数据、不超上限，只是"多留了几份"——
只有专门盯着份数的那一项能抓住。

### 顺带排除的一个方案：`inhibit_rules`

本来这轮想做"服务宕机时抑制它身上的派生告警"。实测是可以生效的（AM 0.28.1：
`/api/v2/alerts` 里被抑制的那条 `status.state=suppressed`、`inhibitedBy` 指向源头，
源头 resolve 后它自己变回 `active` 并在下一轮补发），但想清楚之后没留：

- 本地真实宕机时，被抑制方主要是 5xx 类告警，而服务抓不到指标时这些计数本身会衰减，
  抑制省下的往往只是"那一条"，收益有限；
- `equal: [application, env]` 一旦写错一个键，就会把一个服务的问题静音成"没问题"，
  而这个错误的代价比刷一条通知大得多。

所以配置保持原样（`deploy/alertmanager/alertmanager.yml` 未改），这条结论记在这里，
省得下次再花一遍时间验证。

动到的文件：`scripts/alert-sink.py`（`--max-bytes`/`--keep`/`rotate()`/`append_record()`/`WRITE_LOCK`）、
`scripts/verify-alert-sink-rotate.py`（新增）、`.github/workflows/build.yml`、`README.md`、`docs/TESTING.md`。

### CI 验收（run 51199419606，提交 d9cce36）

`verify` 8 步 65 秒、`integration-business` 44 步 17 分 17 秒、`integration-ops` **50 步 30 分 49 秒**，
整轮 **32 分 21 秒**，全绿。

新步骤「接收端落盘到点轮转」在第 40 位，**1 秒**——它自己起五个临时 sink（9330~9335），
每个只写十几到几十条就收工，不碰 Alertmanager、不碰任何容器，所以放在 `integration-ops`
最稳的一段里也不会被别的用例干扰。

同一轮里已有的 5xx / 分组 / 适配器脚本全部照旧通过，说明默认 8MB 上限下行为与从前一致。

## 2026-12-22（第一百二十五轮）：规则写了，不等于测过

`promtool test rules` 只跑"测试文件里写了什么"。它**不会**告诉你 `rules.yml` 里有一条规则
压根没被任何用例覆盖——新加一条规则、忘了加用例，CI 依旧是绿的。

而没被测过的规则，恰恰是最容易出问题的那一条：label 名改了、指标名拼错、阈值方向反了，
这些在规则文件里看着都"很正常"，只有用例能钉住。

**它顺手抓到一个真问题**：`YichenQueryJobPausedLong`（暂停超过 1 小时升级为 critical）
只有"涨到 3700 会响"这一个用例，`> 3600` 是**开区间**这件事从来没被验证过——
有人把它改成 `>= 3600`，3600 秒（1 小时整）就会开始报警，而所有检查都是绿的。
本轮补了 11b 块：暂停恒为 3600 秒，`eval_time: 8m`，`exp_alerts: []`。

### 五项

| 项 | 查什么 | 现状 |
| --- | --- | --- |
| A1 | 规则清单能不能解析出来 | 19 条，6 个 group |
| A2 | 规则名有没有重名 | 无 |
| A3 | 命名前缀是否统一 `Yichen` | 19/19 |
| B1 | 用例里的 `alertname` 都真实存在 | 无孤儿（规则改名后会立刻红） |
| C1 | 每条规则至少被一个 `alert_rule_test` 引用 | 19/19 |
| D1 | 每条规则至少两处断言（既测触发也测不触发） | 补完 11b 后 19/19，用例块 26 个、引用 50 次 |
| E1 | 在 prometheus 容器里真跑一遍 promtool | SUCCESS |

### 四组反证（每份都是 /tmp 副本，不碰仓库文件）

| 改法 | 结果 | 说明 |
| --- | --- | --- |
| 删掉 11b 边界块 | 1/5（D1 红） | 只测"会响"没测"不响"，覆盖强度立刻掉下来 |
| 删掉 `YichenJvmHeapHigh` 的两个用例块 | 2 项红（C1 + D1 连带） | 漏测是 C 项；连带把只被删剩一条的邻居也点出来 |
| 用例里 `YichenRateLimited` 写成 `YichenRateLimitd` | 3 项红（B1 + D1 + E1） | B 抓"测试指着已改名的规则"，E 因为 promtool 报未知规则一起红 |
| 规则 `> 3600` 改成 `>= 3600` | **只有 1/5（E1 红）** | 静态检查全绿，只有真跑才看得出 3600 秒也开始报警了 |

最后一行是本轮的意义所在：静态审计能保证"每条规则都有人管"，
但保证不了"管得对"——那必须让 promtool 拿真实序列跑一遍。

### 两个坑

- `docker cp` 进容器的文件是 `root:root 0600`，容器里 prometheus 用户读不了，
  promtool 报 `open /tmp/.../rules_test.yml: permission denied`；cp 完要 `chmod -R a+r`。
- 测试里的 `rule_files: rules.yml` 是**相对测试文件所在目录**的路径，
  所以两份文件必须放进容器里的同一个临时目录，不能各自丢 `/tmp`。

动到的文件：`scripts/verify-alert-rule-test-coverage.py`（新增）、
`deploy/prometheus/rules_test.yml`（新增 11b 块）、`.github/workflows/build.yml`、
`README.md`、`docs/TESTING.md`。

### CI 验收（run 50992649963，提交 3345c3c）

`verify` 8 步 62 秒、`integration-business` 44 步 18 分 3 秒、`integration-ops` **49 步 33 分 29 秒**，
整轮 **34 分 47 秒**，全绿。

新步骤「每条告警规则都有 promtool 用例」在第 39 位，**1 秒**——
容器里 prometheus 已经在跑，`docker cp` 两份文件加一次 promtool 就是一次子进程的事。
它也顺带成了 11b 边界用例在 CI 里的唯一守卫：`>= 3600` 那种改法只有这一步会红。

## 2026-12-22（第一百二十四轮）：第 8 个服务上线，这条告警的 application 就空了

### 根因是"枚举"

`up` 只有 `job` / `instance` 两个身份标签，`application` 是 `YichenServiceDown` 自己补的。
补法是在规则里枚举服务名：

```text
label_replace(..., "application", "yichen-$1", "instance",
              "(order-service|payment-service|product-service|inventory-service|user-service):.*")
label_replace(..., "application", "yichen-$1", "instance", "(auth|gateway):.*")
```

而 `prometheus.yml` 的 `targets` 是**另一份清单**。两份清单靠人同步：

- 新服务加进 targets，忘了改正则 → 这条告警 `application` 是空串；
- `group_by: [alertname, application, instance]` 里那个键恒空 → 群标题「application=-」、
  适配器正文「服务：-」，值班不知道该翻哪个服务（第九十七轮修过一次，修法就是这份枚举）。

枚举把下一次漏写进了结构里。这一轮不改正则（7 个服务时它是对的），而是把"两处必须一致"
变成一条秒级断言。

### 新增 `scripts/verify-alert-label-coverage.py`（5 项，0.3 秒，只读）

| 项 | 判据 |
| --- | --- |
| A | 从 `prometheus.yml` 的 `job_name: yichen-services` 抠出 targets |
| B | 从 `rules.yml` 的 `YichenServiceDown` 里抠出 `(模板, 正则)` 映射对 |
| C | 两边服务名集合**完全相同**（少了→补不出 application；多了→正则里有幽灵服务） |
| D | 逐个 target 模拟一遍：命中、非空、等于 `yichen-<服务名>`、且不等于 instance 本身 |
| E | Prometheus 里 `up{job="yichen-services"}` 的 instance 集合与 targets 一致（防"改了没生效"） |

D 项为什么要单独存在：C 只比"名字对不对得上"，D 才验"补出来的值对不对"。

### 反证（三份副本，不动仓库文件）

| 改法 | 结果 | 红了哪几项 |
| --- | --- | --- |
| targets 加一个 `report-service:8206` | 2/5 | C、D、E |
| 正则从 `(auth|gateway):.*` 改成 `(auth:.*)` | 3/5 | C、D |
| 模板从 `yichen-$1` 改成 `$1` | 4/5 | D |

第二行值得单独说：D 的输出是 `gateway:8088 →（空）；auth:8200 → yichen-auth:8200`。
**部分命中比全空更阴**——有一个服务看着是对的，只有另一个是空的，翻配置时很容易以为改对了。

动到的文件：`scripts/verify-alert-label-coverage.py`（新增）、`.github/workflows/build.yml`、
`README.md`、`docs/TESTING.md`。

### CI 验收（run 50980710612，提交 014ac3b）

`verify` 8 步 64 秒、`integration-business` 44 步 18 分 6 秒、`integration-ops` **48 步 32 分 35 秒**，
整轮 **33 分 53 秒**，全绿。

新步骤「application 还在不在」在第 38 位，**不到 1 秒**——纯静态比对加一次即时查询，
它不占时间，所以放在 `integration-ops` 最后也不会拖慢任何东西。

只补这段文档的提交 `b0f3b18` 又跑了一轮（run 50986592176）：verify 8 步 60 秒、
A 44 步 18 分 10 秒、B 48 步 33 分 23 秒，同样全绿。

## 2026-12-22（第一百二十三轮）：改配置把告警改哑了，谁看得出来

### 一次真实的手滑长什么样

有人改 `alertmanager.yml`，缩进错了一格，`curl -X POST :9093/-/reload` 打完就走。Alertmanager
**拒了这次 reload**、继续用旧配置跑——这在设计上是对的，但如果没人看响应体，第二天你会发现
"配置明明改了却没效果"。

更坏的一条：坏配置已经躺在磁盘上。这个文件是 `:ro` 单文件挂载，容器下次重启会读它——
**起不来，所有告警通道同时断掉**，而根因是一小时前那一格缩进。

### 实测（Alertmanager 0.28.1）

| 动作 | 结果 |
| --- | --- |
| 写坏 `resolve_timeout: [1m` 后 reload | `500`，正文 `failed to reload config: yaml: line 5: did not find expected ',' or ']'` |
| 坏配置下的 `config.original` | 1384 字符、sha 与基线相同——旧配置逐字还在跑 |
| 坏配置下 POST 一条告警 | `200`，10 秒后落到接收端（通道没断） |
| 文件还原后 reload | `200`，`config.original` 仍是那条 |

### 新增 `scripts/verify-alertmanager-config-guard.py`（6 项，本地 3 秒）

| 项 | 验的是什么 |
| --- | --- |
| A | 基线：文件字节 sha + `config.original`（解析后的规范形式，不是文件内容） |
| B | 写坏后 reload 必须非 2xx，且正文写明原因 |
| C | 坏配置时 `config.original` 与基线**逐字相同** |
| D | 坏配置时 AM 仍收告警：探针进接收端（:9099） |
| E | 还原后 reload 回 200，生效配置仍是基线那条 |
| F | 文件字节级还原（sha 与备份一致），不把坏配置带进下一个步骤 |

C 项为什么比的是 `config.original` 而不是文件：文件 3087 字节（含注释），生效配置 1384 字符
（规范化后）。拿文件比会永远不等，也就永远在报"配置变了"——这是反证里第二行证明的事。

### 两个坑

一、**`POST /api/v2/alerts` 收的是数组**，不是 `{"alerts": [...]}`：

```text
400 {"code":400,"message":"parsing alerts body from \"\" failed, because json: cannot unmarshal
object into Go value of type models.PostableAlerts"}
```

第一版就是这么写的，D 项当场红在 400。

二、**探针标签固定 → 连跑第二遍收不到**。AM 对同组同标签的告警在 `repeat_interval: 1h` 内
只通知一次，实测 4/6。给探针加一个 `run` 标签带 pid 就好了——和上一轮 grouping 脚本同一个坑，
这是第二次踩，说明"探针必须唯一"该当成习惯而不是灵感。

### 反证

| 改法 | 结果 | 红了哪项 |
| --- | --- | --- |
| reload 请求根本没发（拿 `/api/v2/status` 冒充 reload） | 5/6 | B |
| 把磁盘文件当"生效配置" | 5/6 | C |
| payload 用 `{"alerts": [...]}` | 5/6 | D |
| 还原 | 6/6 | — |

### 两处防御

- `write_in_place()`：必须原地写。`mv` / `sed -i` 会换 inode，`:ro` 单文件挂载看到的还是旧文件，
  脚本会验出一个"reload 没生效"的假象（第一百一十一轮踩过）。
- `SIGTERM` 转异常：CI 的 `timeout-minutes` 到期会发 TERM，默认行为是进程当场死、`finally` 不执行。
  这一步的 `finally` 负责把改坏的文件写回去——留在坏状态会把后面所有步骤一起带下水。

动到的文件：`scripts/verify-alertmanager-config-guard.py`（新增）、`.github/workflows/build.yml`、
`README.md`、`docs/TESTING.md`。

### CI 验收（run 50975268439，提交 3124949）

`verify` 8 步 51 秒、`integration-business` 44 步 18 分 13 秒、`integration-ops` **47 步 33 分 52 秒**，
整轮 **34 分 56 秒**，全绿。

新步骤「改坏配置会不会把告警改哑」在第 37 位，**12 秒**。本地首次跑 11~23 秒、之后 3 秒——
差别在"这个告警组是不是新建的"：新建要等 `group_wait: 10s`，组已存在就按 `group_interval` 立刻推。
CI 每次都是新建，所以稳定在 12 秒上下。

## 2026-12-22（第一百二十二轮）：监控脚本自己崩了，谁来报

上一轮 CI 红在第 27 步「告警分组」：29 秒退出，平时要 199 秒。那一步没被改过，本地也复现不出来。
翻代码找"哪个地方会因为别人同时写文件而崩"，找到三处，全在 `scripts/verify-alert-grouping.py`。

### 一、读到半行就整个脚本没了

sink 是一个进程写、脚本是另一个进程读。大载荷会分几次 `write`，读到的最后一行可能只有半条
JSON。原来这里直接 `json.loads`：

```text
崩了: JSONDecodeError Expecting ',' delimiter: line 1 column 71 (char 70)
```

A、B 都过、C 判页数时正撞上 sink 写一半——这就是"29 秒退出、连结果行都没有"的样子。
改法：坏行 `continue`。半行不是错误数据，是"还没写完"，2 秒后的下一次读会拿到完整行。

### 二、起不来时只说"端口被占着？"

`ensure_sink()` 原来把子进程的 stderr 送进 `/dev/null`，只等一轮 10 秒。现在：

- 先按命令行清掉**自家的** `alert-sink.py` 孤儿（上一步留下的），别人的进程一律不碰；
- stderr 落临时文件，失败时打尾部两行——现在能看到 `OSError: [Errno 48] Address already in use`；
- 最多三轮，CI runner 慢时单轮 10 秒不够；
- A 失败时用 `port_owner()` 说出是谁占着：`占着它的是 pid 65301 python3 -m http.server 9099`。

第一版按子串认孤儿，把跑脚本的那条 `bash -c "... alert-sink.py --port 9099 ..."` 也认成了孤儿，
**把自己的父 shell 杀了**（退出码 137，下一条命令才东窗事发）。现在只认"python 起 + `--port`
后面恰好跟着这个端口"。

### 三、探针名固定，一个小时内跑第二遍就全变"0 页"

Alertmanager 对同组同标签的告警在 `repeat_interval: 1h` 内只通知一次。探针名写死 `case-b`，
同一个 AM 上跑第二遍，B/C/D 全部收不到页。实测撞过一次：孤儿场景 5/6，B 报
`0 页，首页 0 条`。现在探针名带 pid：`case-b-` 加进程号，一批全新告警，与上一轮无关。

### 四、兜底：崩了也要有结果行

`guarded()` 接住任何未预期异常，打 traceback，**照样输出结果行**（`Z 脚本未预期异常`），退出码 1。
监控脚本自己崩掉时，最该说清的是"崩在哪一项"，不是让人从栈里找。

### 五、把 stdout 留进 artifact

`build.yml` 里这一步与新增的「重启之后还记不记得」都改成
`python3 ... 2>&1 | tee /tmp/logs/ 下的日志`（带 `set -o pipefail`）。job 日志匿名取不到，
失败时只有 artifact 这条路能看到脚本自己说了什么。

### 实测

| 场景 | 结果 |
| --- | --- |
| 自家孤儿占着 9099 | 清掉 pid 42885，6/6，79.9 秒 |
| 紧接着再跑一遍（同一个 AM，探针名带 pid） | 6/6，91.9 秒 |
| 别人的进程占着 9099（`python3 -m http.server`） | 5.0 秒失败，抛出占用者 pid + 命令行，退出 1 |
| AM 不可达（`AM=http://127.0.0.1:1`） | traceback + `Z 脚本未预期异常`，1/2，退出 1 |
| 落盘里混一行半行 | `load_records()` 读到 1 条，不崩 |

反证：把 `except ValueError: continue` 去掉，同一份半行文件立刻 `JSONDecodeError`（改前实测）。

动到的文件：`scripts/verify-alert-grouping.py`（`load_records` / `ensure_sink` / `sink_procs` /
`port_owner` / `guarded` / 探针名带 pid）、`.github/workflows/build.yml`（两步 tee 到 `/tmp/logs`）、
`docs/TESTING.md`。

### CI 验收（run 50962320667，提交 d32c620）

`verify` 8 步 58 秒、`integration-business` 44 步 18 分 11 秒、`integration-ops` **46 步 33 分 38 秒**，
整轮 **34 分 51 秒**，全绿。

第 27 步「告警分组」这一次 **86 秒**——上次红的时候是 29 秒，再往前的正常值记的是 199 秒。
差别不在项数（还是 6 项全跑），而在两处：runner 这批更快，以及探针页在 `group_wait` 后的第一轮
就 settle 了。同轮第 36 步「重启之后还记不记得」4 秒。

顺带确认：第一百二十一轮的"去重表落盘"也就此在 CI 上首绿——它自己那个 run（50955132142）红在
步骤 27，代码本身一直是对的。


按"发现问题 → 修掉 → 补测试 → 实跑验证"的顺序记录。每条都标注了动到的文件和验证方式，
方便回溯为什么这么改。

## 2026-12-22（第一百二十一轮）：重启一下就忘了发过什么

上一轮把去重做在进程内存里，收尾时顺手量了一件事：**重启到底会不会撞上重试窗口**。

```
进程 1：推同一页 2 次   → 飞书 1 条（第 2 次被跳）
杀掉重启：再推同一页    → 飞书 2 条
```

会撞。内存表一重启就空，而 Alertmanager 的重试队列不重启——`group_interval: 30s` 补投，
只要适配器在那 30 秒里重启过一次，正在重试的那页就会再发一遍。这不是理论：适配器重启
（改个参数、机器重启、容器 OOM）本来就比一次告警重试窗口慢得多，撞上是概率问题不是运气问题。

### 改法：可选落盘，默认仍是内存

`scripts/alert-forward.py`：

- `DEDUPE_FILE` / `--dedupe-file` / `ALERT_DEDUPE_FILE`：默认空串，行为与上一轮完全一致。
- `dedupe_load(path, ttl, now=None)`：读 JSON 行文件，**丢掉过期的、跳过坏行**。文件不存在、
  权限不对、没有这个目录，一律当空表返回——这文件只用来少发几条重复消息，不值得为它起不来。
- `dedupe_compact(path, table)`：启动时把文件重写成"只剩有效键"。运行期只追加，文件最多
  等于有效键数，不会无限长。用 `tmp + os.replace` 保证不会读到写了一半的整个文件。
- `dedupe_remember`：成功之后除了写内存，还 `open(path, "a")` 追加一行
  `{"k": 指纹, "t": epoch秒}`。**追加失败只打一行 warn**——丢的是"跨重启"这一层，投递本身
  不能受影响。
- `GET /` 多报一个 `dedupeFile`；启动日志多一句
  `去重文件 /var/tmp/yichen-dedupe.jsonl：恢复 3 条未过期，压缩后写回 3 条`。

为什么是 JSON 行而不是 SQLite：这文件只有一个读者一个写者、只按 TTL 判读、单机单进程。
SQLite 要多一层依赖和 WAL 目录，换不到任何东西。为什么启动要压缩：不压缩的话，跑一天下来
文件里全是过期键，重启时读一万行只为留下三条。

### 新增 `scripts/verify-alert-forward-dedupe-restart.py`（10 项，本地 4.7 秒）

| 项 | 验的是什么 |
| --- | --- |
| A | 同一页跨重启不再重发（真 `kill` 进程再拉起来） |
| B | 启动日志报「恢复 1 条未过期」 |
| C | 不同的一页重启后照发，文件跟着长到 2 行 |
| D | **不配文件时重启就忘**（1→2），证明跨重启完全靠那个文件 |
| E | 文件里的过期键启动即丢，压缩后只剩有效的 1 行 |
| F | 文件里有半行（写一半被杀）→ 跳过坏行，进程照常起来并投递 |
| G | `--dedupe-ttl 0` 时不读也不写文件，连推两次发两次 |
| H | 落盘路径不可写 → 只打 warn，投递正常、进程内去重仍在 |
| I | 纯函数：`load` 只留未过期的、`compact` 只写有效的 |
| J | 空路径 / ttl 0 时 `load` 直接返回空 |

D 项是这脚本的锚：如果只验"A 跨重启不重发"，那么任何"永远不去重"的实现都能过；有了 D
（不配文件时必须重发），才证明 A 的通过来自那个文件。

### 反证

| 改法 | 结果 | 红了哪几项 |
| --- | --- | --- |
| 启动不读文件（`dedupe_load` 直接返回空） | 4/10 | A、B、C、E、F、I |
| 成功也不落盘（`dedupe_remember` 不 append） | 7/10 | A、B、C |
| 加载时不过滤过期 | 8/10 | E、I |
| 还原 | 10/10 | — |

"成功也不落盘"只红了三项而不是一片——因为启动压缩仍会写文件，只是内容为空。这也说明
`lines_after_first == 1` 那种"顺便看一眼文件行数"的断言不是装饰。

另回归五套吃同一份投递/渲染的：`verify-alert-forward.py` 15/15、`verify-alert-forward-delivery.py`
9/9、`verify-alert-forward-dedupe.py` 11/11、`verify-alert-time-format.py` 7/7、
`verify-alert-message-budget.py` 8/8。

动到的文件：`scripts/alert-forward.py`（`DEDUPE_FILE` / `dedupe_load` / `dedupe_compact` /
`dedupe_remember` / `--dedupe-file` / `GET /` 加 `dedupeFile` / 启动日志）、
`scripts/verify-alert-forward-dedupe-restart.py`（新增）、`.github/workflows/build.yml`、
`README.md`、`docs/TESTING.md`。

### CI 验收（run 50955132142，提交 59b28c1）：红在步骤 27

`verify` 8/8、`integration-business` 44/44 都绿；`integration-ops` **红在第 27 步「告警分组」**，
29 秒就退出（平时 199 秒），后面 14 步全被 skip，整轮没有跑完。

那一步不是本轮新增的，也不在本轮改动的文件里（本轮只动了 `alert-forward.py` 与新增的
`verify-alert-forward-dedupe-restart.py`）。本地"先跑 delivery、再跑 grouping"连续 5 次全绿，
所以这是环境敏感的偶发，不是逻辑回归。job 日志匿名取不到（403），唯一的线索就是那 29 秒——
这件事留给了下一轮，也顺手暴露了一个更该修的问题：**脚本崩掉时，CI 里连它崩在哪一项都留不下来。**

（补记：修完之后的 run 50962320667 全绿，那一轮的落盘去重代码从未有问题。）

## 2026-12-22（第一百二十轮）：同一页重推十几次，群会被刷爆

上一轮修完"渠道拒收也回 200"，链路里还剩一个问题：**同一页会被推很多次**。翻上一轮（第一百一十五轮）
的实测记录：webhook 集成内部先带退避重试 10 次（10 秒内），全失败才报 `will retry later`，之后按
`group_interval: 30s` 继续补投到 2xx。加上第一百一十九轮做的"部分失败回 502"——飞书成、钉钉 500
时回 502——于是**已经成功的那一侧要陪着被推十几次**。

实测（适配器配两个假机器人，同一页连推 3 次）：

```
1 200 {"delivered": "feishu,dingtalk", "result": "HTTP 200 业务码 0"}
2 200 {"delivered": "feishu,dingtalk", "result": "HTTP 200 业务码 0"}
3 200 {"delivered": "feishu,dingtalk", "result": "HTTP 200 业务码 0"}
同一页推 3 次 → 飞书 3 条；钉钉 3 条
```

### 改法：按渠道记成功凭据

`scripts/alert-forward.py`：

- `page_fingerprint(channel, payload)`：一页的身份 = 渠道 + 状态 + 每条告警的
  `(alertname, startsAt)`，排序后 sha1。**不把 annotations 算进去**——AM 重推之间会把
  `endsAt`、resolved 时间之类补上，算进去就永远命中不了；**不看顺序**——AM 重推时 alerts
  顺序不保证稳定。
- `dedupe_hit(key)` / `dedupe_remember(key)`：进程内字典 + 锁，TTL 默认 300 秒
  （`--dedupe-ttl` / `ALERT_DEDUPE_TTL`，0 关闭），读的时候顺手清过期。
- `deliver()` 循环里：命中就跳过该渠道、日志写 `跳过 feishu：同一页 300 秒内已投递成功过`，
  响应里带 `skipped: "feishu,dingtalk"`。
- **只记成功**：`dedupe_remember` 在 `channel_ok` 为真之后才调。失败那次留痕，第一次重试就会
  被自己挡掉——比不降重更糟。
- **按渠道分开记**：飞书成了不能顺带把钉钉标成已发，否则钉钉永远收不到那一页。

绕路写在这：本来想省掉 `dedupe_hit` 的过期清理，只在 `dedupe_remember` 里清——但一个只发一次的
告警永远不会再写新键，过期键就得靠读来清。300 秒窗口内最多几十个键，读时全扫一遍够了。

### 中途踩的坑：算指纹把整批弄成 502

加完去重先跑既有 15 项适配器断言，`K 坏条目不拖垮整批` 直接红：

```
[FAIL] K 坏条目不拖垮整批 — 适配器回了 HTTP 502（整批被一条坏数据拖死）
```

原因：`page_fingerprint` 里 `alert.get("labels")` 碰上 alerts 数组里的字符串条目（上游中间件改坏
的那种）会抛 `AttributeError`，而算指纹在 `try` 之外，于是一抛就是整批 502——**正是 K 项要防的事，
被我这轮的新代码原样复刻了一遍**。修法是给非 dict 条目直接跳过、labels 不是 dict 就当空。

这件事本身值得记：老断言不是给老代码看的，是给下一次改动看的。

### 新增 `scripts/verify-alert-forward-dedupe.py`（11 项，本地 3.3 秒）

| 项 | 验的是什么 |
| --- | --- |
| A | 同一页连推 3 次，两个渠道各只 1 条 |
| B | 跳过时仍回 200，响应带 `skipped`，第一次不带 |
| C | 日志写清「跳过 feishu：同一页 300 秒内已投递成功过」 |
| D | 换 `startsAt` 就是新的一页，照发 |
| E | 两条告警顺序颠倒算同一页 |
| F | 部分失败后重试：飞书仍 1 条，只补发钉钉 |
| G | 业务码失败那次不记账，重试时照发 |
| H | `--dedupe-ttl 0` 时连推 3 次发 3 次 |
| I | 关掉去重时启动日志写「未开去重」 |
| J | 指纹五个性质：稳定、按渠道、认 startsAt、认 status、顺序无关 |
| K | 坏条目（alerts 里塞字符串）照样算得出指纹 |

G 项刻意用"200 + `code=19021`"而不是 HTTP 500：500 在 `post_json` 里就抛了，压根走不到记账
那一步，验不出"业务码失败被当成成功记下来"这种错。

### 反证

| 改法 | 11 项 | 15 项（既有） |
| --- | --- | --- |
| 失败也记指纹（`dedupe_remember` 提到判断之前） | 9/11（G 红） | — |
| 指纹不分渠道 | 4/10（F、G、J 红） | — |
| 整个去重关掉（`dedupe_hit` 恒 False） | 3/10（A、B、E、F、G 红） | — |
| 去掉非 dict 保护 | 10/11（K 红） | 14/15（K 红） |
| 还原 | 11/11 | 15/15 |

最后一行是这轮最有意思的证据：同一个缺陷在两个脚本里同时被判红，一个是新写的、一个是第一百一十二
轮就有的。

另回归了两套吃同一份渲染的：`verify-alert-forward-delivery.py` 9/9、`verify-alert-time-format.py` 7/7、
`verify-alert-message-budget.py` 8/8。

动到的文件：`scripts/alert-forward.py`（`DEDUPE_TTL` / `page_fingerprint` / `dedupe_hit` /
`dedupe_remember` / `deliver` / `--dedupe-ttl` / `GET /` 加 `dedupeTtl`）、
`scripts/verify-alert-forward-dedupe.py`（新增）、`.github/workflows/build.yml`、`README.md`、
`docs/TESTING.md`。

### CI 验收（run 50937447667，提交 eb8c94e）

整轮 **34.7 分钟**全绿（00:41:24 → 01:16:09）：`verify` 1.0 分、`A · 业务链路` 18.1 分、
`B · 调度 · 告警 · 故障注入` **33.1 分**（45 步，新步骤是第 35 步）。

- 新步骤「同一页重推会不会刷屏」**2 秒**通过（本地 3.3 秒，CI 反而快——假机器人起来得比本机快）。
- `B` 从 44 步变 45 步，`timeout-minutes: 46` 还有 13 分余量。

写回上面这段数据的那次提交（`9b05614`，只改文档）又跑了一轮 **34.8 分钟**（run 50943145911，
`B` 33.3 分 45 步），同样全绿。两轮新步骤都是 2 秒。

## 2026-12-21（第一百一十九轮）：配了两个渠道，钉钉一条也没收到

上一轮刚证明"Alertmanager 会重试失败的投递"，这轮去看适配器到底怎么回它。翻代码时先撞见
一件更基础的事：`deliver()` 里飞书分支、钉钉分支都以 `return` 结尾——

```python
if ARGS.feishu:
    ...
    return "feishu", ...        # ← 到这里就返回了
if ARGS.dingtalk:
    ...
    return "dingtalk", ...
```

配了 `--feishu` 和 `--dingtalk` 两个渠道时，**钉钉那条分支永远走不到**。而启动日志照样打印
`渠道 feishu, dingtalk`，`GET /` 也照样把两个都报成 `true`。

实测：两个假机器人（9098 收飞书、9097 收钉钉），适配器两个都配上，推一页 →

```
适配器回 200 {"delivered": "feishu", "result": "HTTP 200 {\"code\":0}"}
飞书侧收到 1 条；钉钉侧收到 0 条
[forward] 监听 :9100，渠道 feishu, dingtalk
[forward] 已投递 feishu: HTTP 200 {"code":0}
```

第二个坑在"什么算投递成功"：`post_json` 用 `urlopen`，只有 HTTP 非 2xx 才抛异常，所以
**群机器人回 200 但业务码非 0 一律被当成成功**。飞书签名配错回 `{"code":19021,"msg":"sign
match fail"}`，钉钉被限流回 `{"errcode":130101}`，都是 HTTP 200 带错误码。实测：

```
飞书回 200 但 code=19021（签名错）→ 适配器回 200
[forward] 已投递 feishu: HTTP 200 {"code":19021,"msg":"sign match fail"}
```

两件事叠一起的后果：AM 认为投出去了，`repeat_interval: 1h` 内不再重试，这一小时里所有告警
**静默蒸发**——日志里明明写着 `sign match fail`，判据却是"成功"。

### 改法

`scripts/alert-forward.py` 三处：

- 新增 `signed_url(channel, url)`：把飞书/钉钉的加签逻辑从 `deliver()` 里抽出来（秒级 vs
  毫秒级、`quote` 整体转义两个老坑都留在注释里），循环里按渠道名调。
- 新增 `channel_ok(channel, body)`：2xx 之后再看业务码。飞书认 `code` 或 `StatusCode`，
  钉钉认 `errcode`，非 0 判失败；**body 不是 JSON 就认成功**（老机器人回纯文本 `ok`），
  宁可漏判也不把正常的判红。
- 重写 `deliver(payload)`：`targets` 列表装所有配置的渠道，逐个发，成功进 `done`、失败进
  `failed`；有任何失败就抛 `DeliveryError`，消息里点名失败原因和"已成功：谁"。返回
  `("feishu,dingtalk", "HTTP 200 业务码 0")`。
- `Handler.do_POST` 增加 `except DeliveryError` 分支，回 **502**，日志写
  `投递失败（渠道拒收）`，与网络层失败分开。

**取舍写在这里**：部分失败也回 502，代价是已经成功的渠道会被 AM 重试一遍、重复收到同一页。
选"重复"是因为另一头是"丢"——重复的那条带着同样的 `startsAt`，肉眼可辨；丢的那条要等
`repeat_interval` 一小时才有下次机会，而且下次还是可能失败。

### 新增 `scripts/verify-alert-forward-delivery.py`（9 项，本地 5.6 秒）

两个假机器人（`--fs`/`--dt` 可任意指定 HTTP 码与响应体）+ 一个适配器，逐项确认：

| 项 | 验的是什么 |
| --- | --- |
| A | 配两个渠道就发两个：两边各 1 条，`delivered=feishu,dingtalk` |
| B | 两边发的是同一页：飞书 `msg_type=text`、钉钉 `msgtype=markdown`，都含告警名与服务名 |
| C | 飞书 200 但 `code=19021` → 回 502 |
| D | 钉钉 200 但 `errcode=130101` → 回 502 |
| E | HTTP 500 → 回 502 |
| F | 部分失败（飞书成、钉钉 500）→ 502，错误里点名 `已成功：feishu` |
| G | 回纯文本 `ok` → 算成功（200），不许把老机器人判红 |
| H | `--dry-run` 两个渠道都不真发（两侧 0 条，但 `delivered` 仍报两个） |
| I | 纯函数负向：`channel_ok` 对三种拒收体判 False、对四种成功体判 True |

### 反证

- 把 `channel_ok` 开头改成 `return True`（等价于旧实现"只看 2xx"）→ **6/9**，C、D、I 红。
- `deliver()` 里 `targets = targets[:1]`（等价于旧实现"只发第一个"）→ **4/9**，A、B、F、H 红。

还原后 9/9。既有三套吃同一份投递/渲染的断言全部回归：`verify-alert-forward.py` 15/15、
`verify-alert-time-format.py` 7/7、`verify-alert-message-budget.py` 8/8。

动到的文件：`scripts/alert-forward.py`（`DeliveryError` / `signed_url` / `channel_ok` /
`deliver` / `do_POST`）、`scripts/verify-alert-forward-delivery.py`（新增）、
`.github/workflows/build.yml`、`README.md`、`docs/TESTING.md`。

### CI 验收（run 50785196804，提交 d4a2cf6）

整轮 **34.2 分钟**全绿（10:56:44 → 11:30:53）：`verify` 0.9 分、`A · 业务链路` 18.0 分、
`B · 调度 · 告警 · 故障注入` **32.5 分**（44 步）。

- 新步骤「适配器怎么回 Alertmanager」**6 秒**通过（本地 5.6 秒，两个假机器人 + 九次推页）。
- `B` 从 43 步变 44 步，`timeout-minutes: 46` 还有 13 分余量。
- 这轮不动容器、不动 AM 配置，步骤耗时基本就是进程起停的钱。

这轮前后一共跑了三次，数据如下（新步骤三次都是 6 秒，说明它不是靠运气过的）：

| run | 提交 | 整轮 | `B` | 新步骤 |
| --- | --- | --- | --- | --- |
| 50785196804 | `d4a2cf6` | 34.2 分 | 32.5 分 44 步 | 6 秒 |
| 50791198815 | `2f78742` | 35.1 分 | 33.7 分 44 步 | 6 秒 |
| 50797159730 | `0648b2f` | 35.2 分 | 33.8 分 44 步 | 6 秒 |
| 50803356005 | `1a21608` | 35.3 分 | 34.1 分 44 步 | 6 秒 |

后三次都是只改文档的提交顺带触发的，`A` 分别 18.4 / 18.6 / 18.1 分，波动不到半分钟。

## 2026-12-21（第一百一十八轮）：`--max-chars 300`，发出去 665 个字

`--max-chars` 的说明写的是"单条消息的字符预算"，钉钉那边校验的也是**整条消息**。
这轮拿 `--max-chars 300` 实测：**实发 665**。

预算只算了告警块。头行和尾行完全在账外，而头行里塞的是上游 `group_by` 的标签，
规则是"每个 key 取 40 字、**不限个数**"——`group_by` 在 Alertmanager 那边配，我们只能管渲染。
8 个长标签就能把一整页顶穿。

第二个坑在同一处：单条告警本身就超预算时（K8s 那种超长 instance、或多行 description），
旧逻辑把这一条整块丢掉，整页只剩：

```text
【告警触发】共 1 条

…还有 1 条未展开（本页共 1 条）
```

占了一次推送，一个字段都没给，读起来还像 bug。

三处改动：

1. **标签封顶**：`group_tag()` 拼完按 `TAG_MAX_CHARS`（默认 120）截断并补 `…`。
   省略号也算一个字，所以是截到 119 再补——不然"上限 120"会变成 121。
2. **把固定开销算进预算**：`fit_alerts()` 多收一个 `reserve`（头行长度 + 尾行预留 60），
   只在 `budget - reserve` 里装块。尾行长度取决于"还有几条"，是循环依赖，
   所以按最坏情况预留，最后再用 `compose()` 兜一次底。
3. **单条超预算 → 给截断版**：`trim_block()` 整行整行地留，末尾标 `…（已截断）`。
   宁可给一条只剩前几行的，也比空页有用。连一行都放不下时（预算 80 那种极端），
   尾行改成「字符预算不足，本页只报条数」——原来那句"还有 1 条未展开（本页共 1 条）"
   自相矛盾，等于骗人。

新增 `scripts/verify-alert-message-budget.py`（8 项，10 秒），把 `--max-chars` 压到 300
（误差放大十倍）逐条钉：整页不超、头行还在且条数真实、长标签截到 120、单条超预算有截断版、
尾行条数对得上、预算 80 也不超。

反证：把 `reserve` 临时改回 0（旧口径），脚本 **5/8**——B 整页 420 > 300、F 尾行对不上、
G 预算 80 时 85 字。还原后 8/8。既有的 15 项（含"100 条不顶穿 5000"）与第七轮的 7 项时区
断言复跑全绿。

动到的文件：`scripts/alert-forward.py`（`TAG_MAX_CHARS` / `trim_block` / `fit_alerts(reserve)` /
`compose`）、`scripts/verify-alert-message-budget.py`（新增）、`README.md`、`docs/TESTING.md`、
`.github/workflows/build.yml`。

### CI 验收（run 50777839378，提交 463a1f5）

整轮 **36.1 分钟**全绿（10:13:00 → 10:49:06）：`verify` 1.1 分、`A · 业务链路` 18.4 分、
`B · 调度 · 告警 · 故障注入` **34.2 分**（42 步）。

- 新步骤「一条消息到底多长」**4 秒**通过（本地 10 秒，差在轮询间隔）。
- 上一步「群文案的『开始于』是几点」3 秒，与上一轮一致。
- `B` 的 `timeout-minutes: 46` 仍有余量（34.2 分）。

## 2026-12-21（第一百一十七轮）：群里那句「开始于」，是几点？

第一百一十二轮验过文案的头行和「持续」，没验过被直接抄下来的那个时间。这轮拿一条真实载荷
重放，看到的是：

```text
[forward] 17:20:56 收到 firing 1 条
开始于：2026-12-21T07:06:23
```

同一页里两个时钟——日志行是本地时间，`开始于` 是 Alertmanager 的 **UTC 原串**截了前 19 个字符。
差整整 8 小时。值班的人按"开始于"往回推影响面、对监控图上的拐点，整体错 8 小时，
而且是"看着很确定"的那种错：格式齐整、没有时区、也没人会觉得它不对。

改成：

```text
开始于：2026-12-21 15:06:23（北京时间）
```

三处值得记：

1. **时区要写死偏移，不能用 `astimezone()` 跟着进程走。** 本机是 CST，CI runner 是 UTC。
   跟着进程走的结果是本地看到 15:06、CI 上看到 07:06——本地绿、线上错，最难查的一类。
   实现里用 `timezone(timedelta(hours=ALERT_TZ_OFFSET))`，默认 +8，可配。
2. **解析不了就别装成换算过。** `_parse_ts()` 天然返回 naive datetime（它只吃前 19 个字符），
   所以必须显式 `replace(tzinfo=utc)` 再转；解析失败时写成 `（时区未识别）` 并保留原串，
   而不是丢掉这一行或原样伪装。
3. **换时区不许动「持续」。** 持续是 `endsAt - startsAt` 的差值，两个都是 UTC，
   换算反而会引入误差。E 项专门钉住：改完时间渲染，`持续：1 分 30 秒` 必须一字不差。

新增 `scripts/verify-alert-time-format.py`（7 项，15 秒）：固定载荷 `07:06:23Z` → 期望
`15:06:23`，不看运行时刻；再把进程用 `TZ=UTC` 起一次，输出必须不变；最后把旧格式那种行
喂给判据，必须判红（纯函数，证明判据不是恒真）。

反证做了一轮：把实现临时退回 `parsed.astimezone()`，脚本 **4/7**（C/E/F 全红：
本地就写成 07:06:23，`TZ=UTC` 下更明显）；还原后 7/7。

动到的文件：`scripts/alert-forward.py`（`started_text()` + `TZ_OFFSET_HOURS`）、
`scripts/verify-alert-time-format.py`（新增）、`README.md`、`docs/TESTING.md`、
`.github/workflows/build.yml`。

### CI 验收（run 50769231164，提交 2883647）

整轮 **35.5 分钟**全绿（09:23:17 → 09:58:47）：`verify` 1.2 分、`A · 业务链路` 17.5 分、
`B · 调度 · 告警 · 故障注入` **33.5 分**（41 步）。

- 新步骤「群文案的『开始于』是几点」**3 秒**通过（本地 15 秒，差在轮询间隔）。
  CI runner 本身就是 UTC，这一步在那边绿，等于顺带证明了 F 项在真实 UTC 环境里也成立。
- 「接收端不在时告警去哪了」53 秒，与上一轮 52 秒一致。
- 既有的 15 项适配器断言（`verify-alert-forward.py`）本地复跑仍 15/15——改渲染没碰坏它。

## 2026-12-21（第一百一十六轮）：CI 红了一次，只有一秒，而日志我们读不到

第一百一十五轮推上去的 CI run `50754950591` 里，`集成验证 A` 第 31 步
「库存回补毒单有人工出口」用 **1 秒**红了（08:06:39 → 08:06:40）。A 红，B 被取消，
整轮红。可这一步上一轮（`50748527934`）是绿的，代码也没动过。

**想查，查不了。** job 日志的 API 是 `403`——匿名只能看 run/job/step 的结论与起止时间，
拿不到任何一行 stdout。本地重跑同一个脚本 8/8 通过。也就是说：

> 一个 1 秒就红、又没有任何输出的断言，等于没有信息。红的是"我们看不见"。

所以这轮不改业务逻辑，只把这一步做成**能自证**的：

1. **加前置探活 A0**：跑任何 SQL 之前先 `SELECT 1`，最多等 20 秒。连不上就把
   `docker compose ps mysql` 和 `logs --tail 40 mysql` 一起打到 stdout 上——
   CI 上这些是能看见的（步骤输出），比 job 日志靠得住。
2. **SQL 报错带上下文**：原来是 `RuntimeError("SQL 失败: " + stderr)`，语句本身没留。
   现在抛的是 `SQL 失败 [语句前 90 字] -> 返回码 | stderr: ...`。1 秒红的时候，
   能一眼分出"连不上 / 表不存在 / 语句写错"。
3. **异常不再裸退**：`__main__` 里 `try/except` 打 traceback，并补一行
   `::error::`。第一百一十四轮踩过"异常被 finally 吞掉，只剩 0/0 通过"。

负向两段（`--negative`，几秒跑完）：

```text
[PASS] A0 在 MySQL 不可达时红，并打出 ps / logs：service "mysql-typo" is not running |
       ps: no such service: mysql-typo || logs: no such service: mysql-typo
[PASS] 坏语句的报错带语句头与 stderr：SQL 失败 [SELECT 1 FROM t_order_typo LIMIT 1;] -> 1 |
       stderr: mysql: [Warning] ... ERROR 1146 (42S02) at line 1: Table 'yichen_order.t_order_t
```

正向仍是 9/9（多了 A0 这一项）。

**根因没定死，这点要说清楚。** 一个 1 秒的失败，最像的是 `docker compose exec`
在那一刻没能进容器（compose 会说 `service "mysql" is not running`），而前一秒上一步
刚用它跑完 SQL；但拿不到日志就没法证实。这轮能做的是：下次再发生，脚本自己把
`ps` 和 `logs` 打在步骤输出里，不用再猜。

动到的文件：`scripts/verify-stock-release-stuck.py`（加 A0、`--negative`、诊断输出）、
`README.md`、`docs/TESTING.md`。

### CI 验收（run 50759978941，提交 5f7935d）

整轮 **35.5 分钟**全绿：`verify` 1.1 分、`A · 业务链路` 18.1 分、`B · 调度 · 告警 · 故障注入`
**34.1 分**（40 步）。

- 第 31 步「库存回补毒单」这次 **2 秒**通过（08:40:19 → 08:40:21）——上一轮是 1 秒红，
  现在多了 A0 的 `SELECT 1`，说明那一秒确实是瞬时抖动，不是脚本本身的问题。
- 第一百一十五轮加的「接收端不在时告警去哪了」在本轮 **52 秒**通过，与本地 51 秒一致。
- 「闪断不报警」218 秒（上一轮 209 秒）。

`B` 的 `timeout-minutes: 46` 仍有 12 分钟余量。

## 2026-12-21（第一百一十五轮）：接收端不在的那几十秒，告警去哪了

前面十几轮（包括刚过去的"不该响的时候"）都默认一件事：接收端活着。它其实是这条链路上
最脆的一环——进程被 kill、发版重建容器、9099 被别的验证脚本占着，都算"不在"。
那段时间进来的告警，是排队等它回来，还是投一次失败就没了？这是告警的最后一公里，从没验过。

结论：**Alertmanager 不丢。** 失败的通知留在 notification log 里，按 `group_interval`
（本项目 30 秒）一直重试到对端回 2xx。实测接收端停掉 40 秒再起，那条 firing 照样补到了，
`startsAt` 还是当初推入的时刻，不是重试时新造的一条。

新增 `scripts/verify-alert-delivery-retry.py`（7 项，约 51 秒；`--negative` 约 1 分 41 秒）。
它不碰任何业务容器，靠 `POST /api/v2/alerts` 直接塞探针，所以能在 CI 里跑得很快。

四处值得记的：

1. **"失败"这件事本身要留痕，否则无从判起。** 判据不是"AM 里还有这条"，而是
   Alertmanager 日志里那行 `Notify attempt failed, will retry later`——它才证明
   "投递真的失败过、并且被排进了重试"。只断言"接收端没收到"，一条被静默丢掉的通知也能过。
2. **`docker logs --since 6m` 会把上一轮同名探针的失败也捞进来。** 只按 alertname 匹配就是假绿。
   判据里加了第二道：从日志行里抠出 `time=...Z`，必须晚于本次推入时刻。
3. **webhook 内部先自己重试 10 次**（10 秒内打完，失败才报
   `notify retry canceled after 10 attempts`），之后才交给 dispatcher 按 `group_interval`。
   所以推完探针要静默 40 秒再起接收端，否则验到的是"同一轮快速重试"而不是"下一轮补投"。
4. **探针的 alertname 必须每类不同。** `group_by` 里没有 `probe` 标签，同名探针会被并进
   同一个组，上一轮的解除页和这一轮的 firing 挤在一起，数不清是哪一次。

负向（`--negative`）：用一个只回 500 的假接收端占住 9099。进程在、端口通，但 Alertmanager
照样失败、照样重试，落盘永远 0 条——
`[PASS] 负向符合预期：接收端回 500 时，Alertmanager 一直重试、落盘 0 条 — D 会因此判红`。
这条负向专门证明"起了个进程就算过"是假判据。

顺手记一个现场发现：本轮开工时 AM 里挂着一条**一小时前**的失败通知（第一百一十四轮负向把
接收端杀了以后，那条解除页一直没投出去，重试到这次才成功）。也就是说，接收端长期不在时，
过期页会一直攒着，等它回来一次性补投——值班的人可能收到一小时前的"已恢复"。

动到的文件：`scripts/verify-alert-delivery-retry.py`（新增）、`README.md`、`docs/TESTING.md`、
`.github/workflows/build.yml`。

### CI 验收（run 50754950591，提交 afe6ad4）

新步骤 **54 秒**通过（08:19:57 → 08:20:51），比本地 51 秒差不多——`group_interval` 那 30 秒
在 2 核 runner 上也一样等着，没有偷工。

但**整轮是红的**，红在与本轮无关的一步：`集成验证 A` 的第 31 步「库存回补毒单有人工出口」
用了 **1 秒**就失败（08:06:39 → 08:06:40）。A 一红，B 在 08:24:51 被取消（当时跑到第 34 步）。
也就是说本轮的新步骤这次能过，只是没等到 B 跑完。下面第一百一十六轮专门处理这 1 秒。

## 2026-12-21（第一百一十四轮）：不该响的时候，真的没响吗

前面十几轮验的全是"响起来之后"。没有一轮验过**不该响的时候真的没响**——而告警噪音的源头
恰好在这儿：服务重启、发版滚动、一次 GC 卡顿，容器冻三四十秒又回来。`for: 1m` 要是没生效
（或被改短），值班手机上就是一片"XX 已下线"，人很快就学会无视它。

新增 `scripts/verify-alert-for-window.py`（6 项，约 4.5 分钟）：同一条规则、同一个服务，
**闪断 35 秒不报、冻够 85 秒一定报**。

三处最关键：

1. **`docker stop` 测不出"停 35 秒"。** Spring 起回来要 30 秒，`up=0` 的窗口是
   35 + 30 = 65 秒，早越过 `for: 1m`。第一版第一轮绿、第二轮就红在 C（采到 firing）——
   第一轮没红只是运气好，`start_service()` 那 30 秒的采样盲区正好盖住了 firing。
   改成 `docker pause` / `docker unpause`（unpause 到 health 200 实测 1 秒），
   被测的那段时间才真的由脚本说了算。
2. **"没收到推送"是最容易假绿的断言。** 三道一起看：闪断期间采到过 pending（实测 3~8 次）、
   从未 firing、对照组必须 firing 且接收端必须收到一页。少任何一条都可能只是"脚本没在听"。
3. **采到 firing ≠ AM 推出了。** Prometheus 一 firing 就 unpause，`up` 回 1、告警消失，
   AM 手里只剩解除通知，`group_wait: 10s` 那一跳还没走完。所以要保持冻结再等最多 60 秒。

另外两处沿用上一轮的口径：

- F 项用**落盘载荷里的 `startsAt`**，不用 Prometheus 的 `activeAt`——后者是 pending 开始，
  会得出"只等了 36 秒"的假红。实测落在冻结后 87、91 秒。
- 上一轮的解除通知会补投进来（`receivedAt` 新、`startsAt` 旧），`records_for_us()` 除了看
  `receivedAt`，还要按 `startsAt` 卡一道，D 项就是被它污染过一次。

负向：`--negative` 把 `for` 临时改成 **1s**（先试 10s 擦边不响——冻结后第一次 `up=0`
要等抓取超时 10 秒才记下来），照样只冻 35 秒：
`[PASS] 负向符合预期：for 收成 1s 后，冻结 35 秒就 firing、接收端收到 1 页 → B/C/D 会红`，
还原校验 `duration` 回 60、文件字节一致。

顺带修了一处静默失败：负向里把字符串 `firing_at` 拿去减时间戳，`TypeError` 被 `finally`
吞掉，只留下一个"0/0 通过"——`__main__` 补了 `traceback.print_exc()`。

实跑两轮 **6/6**。

动到的文件：`scripts/verify-alert-for-window.py`（新增）、`README.md`、`docs/TESTING.md`、
`.github/workflows/build.yml`。

### CI 验收（run 50748527934，提交 86f563f）

整轮 **34.6 分钟**全绿：`verify` 45 秒、`集成验证 A · 业务链路` 18.1 分钟、`集成验证 B · 调度 · 告警 ·
故障注入` **33.6 分钟**（之前在 29.7 分钟）。新步骤「闪断不报警、停够才报警」**209 秒**，
在 B 里排第 30 步（紧跟「两个服务一起宕时的分页与部分恢复」199 秒之后）。
B 的 `timeout-minutes` 从 42 提到 46 是够的——真实用量离上限还有 12 分钟余量。
CI 上用 `docker pause` 跑出来同样是 6/6，说明 35 秒 / 85 秒这组数字在 2 核 runner 上也没被
采样抖动打破。

## 2026-12-21（第一百一十三轮）：两个服务一起挂，恢复页里装的是谁

前面十几轮每一段都只在**一个组**里验。真实值班最常见的形态是两个服务一起挂，这时两件事才要命：
两个都宕是各发一页还是揉成一页；先起一个时，解除页会不会把**还在响的那个**也算成"已恢复"——
值班看到「告警恢复」就关单，这里错了就是漏单。

写脚本前先查了这条规则的真实标签，顺手挖出一个真 bug：`up{job="yichen-services"}` 只有 `job` 和
`instance`，**没有 `application`**（7 个实例实测全是 `None`）。`group_by` 里的 `application` 对
`YichenServiceDown` 永远是空的，进 AM 后 `groupLabels.application` 缺失 → 群标题渲染成
`application=-`、适配器正文「服务：-」，值班看了不知道该翻哪个服务。

- `deploy/prometheus/rules.yml`：`YichenServiceDown` 的 `expr` 外面套两层 `label_replace`，
  从 `instance` 反推 `yichen-xxx`（`auth:8200` / `gateway:8088` 不带 `-service` 后缀，所以要第二层）。
  7 个实例实测全部映射正确。
- `deploy/prometheus/rules_test.yml`：`exp_labels` 加 `application: yichen-inventory-service`，
  `promtool test rules` 先过。

新增 `scripts/verify-alert-grouping-resolved.py`（9 项，约 4 分钟）：同时 `docker stop` order 与
payment → 各响一页 → 只 `docker start` order → 验解除页只装 order、payment 此刻没有任何解除推送 →
再起 payment → 验它也各装各的。

四处踩坑：

1. **`config.original` 里 `group_by` 是展开的。** `GET /api/v2/status` 返回的是解析后重新序列化的
   结果，`group_by: [a, b, c]` 变成逐行 `- a` / `- b` / `- c`，按行内数组比永远不等。
2. **写文件和热加载之间有时序，还原也要校验。** `finally` 里写回原字节 + reload 200，`original`
   里却还是负向的 `[alertname]`（文件 `diff` 是一致的）。改成 `apply_and_check`：写 → reload →
   查 `original` → 不等再来，最多 3 次。
3. **负向探针要带唯一标签。** 标签完全相同的探针会被 AM 当同一条去重，`repeat_interval: 1h` 内
   不再发通知，第二次跑负向一页都收不到。
4. **上一轮的解除通知会补投进这一轮的接收端。** `receivedAt` 是本次的时间、`startsAt` 是上一轮的
   ——`pages()` 加了 `fps`（本次 firing 页的 fingerprint）与 `since`（停服务时刻 - 30 秒）两道筛子，
   踩完这两次假红才干净。

5. **改完规则，被守护脚本自己拦下来了。** `verify-alert-rules.sh` 第 1 节有一条"每条规则都必须带
   application"的 lint，豁免条件只认 `by (application)` 和裸 `up{...}`。补了 `label_replace` 之后
   两条都不命中，CI 一跑就红在「告警规则与路由」：
   `✗ 这些规则的表达式丢了 application：YichenServiceDown：label_replace(...)`。
   判据加上「expr 里有 `"application"` 字面量就算带」（`label_replace` 的目标标签）。
   修的时候还踩了个 bash 坑：这段 python 代码是 `python3 -c '...'` 单引号包着的，
   写 `'"application"'` 会当场截断，只能写 `"\x22application\x22"`。

负向两发：① 规则回退成 `up{...} == 0`、停 user-service 等 84 秒真响，落盘
`groupLabels={'alertname','instance'}`、`alerts[].application=None` → B 项必红；② `--negative`
把 `group_by` 临时收成 `[alertname]`（30 秒，探针替代停机），两页并成一页、`groupLabels` 里
`application` 直接消失 → A/B/H 会红。

实跑两轮 **9/9**，停 → 响 72~75 秒；落盘 4 条，`startsAt` 同一个 `05:23:38.856Z`，
order `endsAt 05:24:38` 早于 payment `05:25:38`——先起的先解除，两组互不影响。

动到的文件：`deploy/prometheus/rules.yml`、`deploy/prometheus/rules_test.yml`、
`scripts/verify-alert-grouping-resolved.py`（新增）、`scripts/verify-alert-rules.sh`（lint 判据）、
`README.md`、`docs/TESTING.md`、`.github/workflows/build.yml`。

### CI 验收（run 50738062841，提交 `4bb9039`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.1 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.1 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 39 | 27.9 分钟 |

整轮 29.7 分钟全绿。三个告警步骤：`告警规则与路由` 76 秒、`5xx 按接口报警` 229 秒、
新加的 `两个服务一起宕时的分页与部分恢复` **199 秒**（本地 4 分钟，CI 上停服务响应更快）。
B job 超时 38 → 42 分钟。

## 2026-12-21（第一百一十二轮）：落盘的载荷对了，不代表群里那段字也对

A~K 验的都是 9099 上的**原始 JSON**；值班的人看到的却是适配器翻译出来的那一页——标题里的
`application` 来自 `groupLabels`、正文「服务：」来自 `labels`、`持续` 是适配器自己算的。
合成载荷证明不了这一层（`groupLabels` 是按理想形态自己拼的）。

所以加 L 项：把**这一次真实的解除记录原样重放**给 9100 上的适配器，对渲染出来的那一页断言
四件事——头行是解除页且带 `application=yichen-order-service`；头行**不含** `uri=`（`group_by`
里没有它）；正文「服务：」不是 `-`；「持续」与载荷算出来的秒数一致且带口径。**12 → 13 项**。

两处不能凭直觉写：

1. **dry-run 的响应只有 200 个字符。** `alert-forward.py` 的 dry-run 分支返回
   `json.dumps(msg)[:200]`，够验渠道、不够验整页；整页只在 `--verbose` 的 stdout 里，
   所以只能起进程、写日志、按"页"切（和 `verify-alert-span.py` 同一套）。
2. **`持续` 不一定是 `N 秒`。** 第一版正则 `^(\d+) 秒` 实跑立刻红：
   `正文里没有「持续：N 秒」（实际 ['持续：1 分 15 秒（…）']）`——75 秒会渲染成 `1 分 15 秒`。
   改成 `天/小时/分/秒` 四档求和（只取 `（` 之前那段）再比。

负向：只把**给适配器的那份**载荷的 `application`（`labels` 与 `groupLabels` 两处）抹掉，
J 仍用原载荷所以该绿 → **12/13，只红 L**：

```text
✗ L …标题里没有 application=yichen-order-service：'【告警恢复】共 1 条'；
   正文「服务：」不是 yichen-order-service（labels 没带过去？）
```

实跑 **13/13、约 4 分半**（L 只多花 2 秒），实页
`【告警恢复】共 1 条 · application=yichen-order-service` + `服务：yichen-order-service` +
`持续：60 秒（从开始响算起，不含判定等待）`。

动到的文件：`scripts/verify-http5xx-by-uri.py`（`adapter_page`/`_last_page`/`_span_seconds`、L 项、
`finish()` 兜底清 9100）、`README.md`（13 项）、`docs/TESTING.md`（新增一节）。

### CI 验收（run 50728704816，提交 `864122e`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 0.9 分钟 |
| 集成验证 A · 业务链路 | 44 | 16.9 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 38 | 25.9 分钟 |

整轮 27.6 分钟，三个 job 全绿。「5xx 按接口报警」225 秒（13 项；L 起适配器 + 一次重放，
没有新增等待，比上一轮还少 7 秒——差别在 rate 窗口滚完的快慢）。

## 2026-12-21（第一百一十一轮）：换一类规则解除，身份会不会丢、时长还成不成立

第一百零九、一百一十轮验的都是 `YichenServiceDown`（`up == 0`）：天然带 `instance`、"有没有"型。
`YichenHttp5xxByUri` 是另一类——`sum by (application, uri)` + `rate[2m] + for 1m`，解除的时候
Prometheus 那边序列已经没了，AM 手里只剩上一次的 labels。于是两个新问题：

1. 解除载荷还认不认得出是哪个服务的哪个接口？
2. `endsAt - startsAt` 还成不成立（`for: 1m` 和 `rate[2m]` 是两个不同的滞后源）？

答案加在已有的 5xx 脚本里，**不新增等待**（复用已有的解除载荷）：**10 → 12 项**。

三处不能凭直觉写：

1. **`labels` 和 `groupLabels` 都要看。** 适配器标题用 `groupLabels`、正文「服务：」用 `labels`，
   只验一处，另一处空了照样出现「服务：-」。J 项两处都断言 `application`，另断言
   `uri == /orders` 且不是 `UNKNOWN`（网关侧同一次故障记为 `uri=UNKNOWN`，混进来就是两个接口）。
2. **K 的基准不能用"打了多久"。** 第一版拿打 503 的窗口当基准、容差 120 秒，跑出
   算出 **60 秒**、窗口 **133 秒**、差 73 秒"通过"——这两个数本来就不同：`startsAt` 要等
   `for: 1m` 满足后才起算，`endsAt` 是 24 个 503（24 × 2.5 秒 = 60 秒）滑出 120 秒窗口那一刻。
   改成和**脚本自己的两次观测**比（第一次在 `/api/v1/rules` 看到 firing、第一次看到它消失），
   容差 30 秒：实跑载荷 60 秒 / 看着响 60 秒（差 **0 秒**），流量窗口 121 秒当旁证。
3. **负向副本必须放回 `scripts/`。** 脚本起接收端用 `dirname(__file__)/alert-sink.py`，
   副本放 `/tmp` 就去找 `/tmp/alert-sink.py`，sink 立刻退出、A 项直接红
   `接收端 9099 端口起不来`——连着撞了两次，和 `verify-alert-rules.sh` 的 `.neg-*.sh` 同一个坑。

负向：副本里在 I 之后改解除载荷（删 `labels.application`、`uri` 改 `UNKNOWN`、
`endsAt` 拉到 `startsAt + 600s`）→ **10/12**，只红 J、K：

```text
✗ J …labels 的 application=None；labels 的 uri='UNKNOWN'；解除载荷里混进了 uri=UNKNOWN…
✗ K 载荷 599 秒，我们看着它响了 60 秒，差 539 秒——这个数不是从载荷算出来的？
```

实跑 **12/12、约 4 分半**（两轮都过；K 两次都是 60 秒 / 60 秒，流量窗口 133 → 121 秒）。

动到的文件：`scripts/verify-http5xx-by-uri.py`（`_parse_ts`、`find_pushed` 返回所在记录、
流量/观测时间点、J/K 两项）、`README.md`（12 项）、`docs/TESTING.md`（新增一节）。

### CI 验收（run 50723284615，提交 `236b344`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 0.9 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.1 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 38 | 25.3 分钟 |

整轮 26.6 分钟，三个 job 全绿。「5xx 按接口报警」232 秒（12 项，比上一轮多 2 秒——
J/K 复用已有解除载荷，没有新增等待）。

## 2026-12-21（第一百一十轮）：`持续：30 秒` 和停机 79 秒对不上，没人会信这个数

第一百零九轮把时长验成真值之后，同一场景的两组数就露出来了：停机 **79 秒**，解除页写
`持续：30 秒`。两个数都没错——`持续 = endsAt - startsAt`，而真实规则的 `startsAt` 是 `for: 1m`
满足之后才开始算的（实测停机 75~81 秒、算出 30~60 秒，差值就是那条 `for`）。错在**文案没写口径**：
值班的人看到 30 秒会先怀疑算错了，还可能据此低估影响面。

改法很小：`alert-forward.py` 加一个 `SPAN_NOTE` 常量，`持续：` 那行变成
`持续：30 秒（从开始响算起，不含判定等待）`。

三处要一起改，漏一处就是假绿：

1. **说明里刻意不放数字。** 三处解析都按"`持续：` 后第一个数值段"取值
   （`verify-alert-span.py` 的 `span_seconds()`、`verify-alert-rules.sh` 第 8 节的内联 python、
   适配器单测），写成"不含 1 分钟 `for` 等待"的话 `1 分钟` 会被算进时长，数字当场变 90 秒。
   `span_seconds()` 另外加了 `split("（")[0]` 当后路。
2. **单测 O 项**：原来只断言含 `持续：4 分 12 秒`，现在用 `elif` 再断言含 `不含判定等待`，
   缺数字和缺口径分别报不同的错（15 项不变）。
3. **规则脚本第 8 节**：复用已有解除页再 grep 一次口径，21 → **22 项**，不新增等待，
   耗时仍 78 秒。**`verify-alert-span.py` 的 D 项**：有数字但没口径时单报
   `有数字（45 秒）但没写「不含判定等待」`。

负向：把副本里的 `f"持续：{span}{SPAN_NOTE}"` 改回 `f"持续：{span}"`——
单测只红 O（14/15，`「持续」后面没有口径说明…`）；span 脚本只红 D（5/6），
**E 照样绿**——正好说明"数字算对了"和"文案能看懂"是两件事，得各有各的断言。

实跑：规则脚本 **22/22、78 秒**（实页 `持续：0 秒（从开始响算起，不含判定等待）`）；
span 脚本 **6/6、117 秒**（真规则页 `持续：30 秒（…）`，AM 里响了 30 秒、误差 0、停机 79 秒）；
适配器单测 **15/15**。

动到的文件：`scripts/alert-forward.py`（`SPAN_NOTE` + 文案）、`scripts/verify-alert-forward.py`（O 项）、
`scripts/verify-alert-rules.sh`（第 8 节第 22 项）、`scripts/verify-alert-span.py`（解析 + D 项）、
`README.md`（22 项 / 带口径）、`docs/TESTING.md`（新增一节）。

### CI 验收（run 50715933243，提交 `8da3635`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 0.9 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.1 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 38 | 25.2 分钟 |

整轮 27.1 分钟，三个 job 全绿。「告警规则与路由」75 秒（22 项，比上一轮少 2 秒——
多出来的那条只是从同一页再 grep 一次），「恢复页的持续时长」125 秒。

## 2026-12-21（第一百零九轮）：`持续：45 秒` 是算出来的还是写死的，没人证明过

上一轮给解除页补了 `持续：N 秒`，但两层证据都到不了"数值真"：`verify-alert-forward.py` 喂的是
**合成载荷**（只证明分段格式对），`verify-alert-rules.sh` 第 8 节用的是 `POST /api/v2/alerts`
造的探针——而 AM 收到带 `endsAt` 的 POST 时会把 `startsAt` 一起写成那一刻，那条恢复页必然是
`持续：0 秒`。真实时长只有**规则自己评估出来的告警**给得出。

新增 `scripts/verify-alert-span.py`（**6 项**），用生产里现成的 `YichenServiceDown`
（`up{job="yichen-services"} == 0`、`for: 1m`）跑一次完整闭环：

```text
docker stop user-service  → up 掉到 0 → for 1m → 真 firing
docker start user-service → up 回到 1 → 真 resolved → 适配器渲染「持续：…」
```

A 前置（在跑 / `up=1` / 无残留 / 适配器就绪 / 临时路由生效）· B 真的 firing · C 起回来后自己消失 ·
D 解除页有 `持续：` 且 > 0 · E 数值与"AM 里真的响着的窗口"吻合 · F 临时路由已还原。

三处不能凭直觉写：

1. **真实规则不带 `bot` 标签，适配器根本收不到它。** 第一版不改配置直接跑，3/5 通过：B、C 都绿
   （72 秒真 firing、54 秒真恢复），D、E 红、适配器日志里一条没有。`group-bot` 挂在
   `matchers: ['bot="true"']` 上，`YichenServiceDown` 只有 `alertname`/`application`(空)/`instance`/
   `severity`，只走 catch-all 的 `local-sink`。所以脚本自己在 `routes:` 后插一条
   `matchers: ['alertname="YichenServiceDown"']` → `group-bot`、`continue: true`（**必须排在
   catch-all 前**，那条没有 `continue`，命中就停），热加载后按 `config.original` 确认吃进去，
   跑完写回备份并复查生效配置里查不到这条 matcher。
2. **不能拿停机时长当基准。** 第一版 E 比"算出多少秒 vs 容器停了多久"，停机 73 秒、算出 60 秒，
   误差 13 秒"通过"了——但那是两件事：`startsAt` 是 `for: 1m` 满足后才算的，停机窗口里那 1 分钟
   pending 不算"在响"。改成比**轮询 AM API 得到的响铃窗口**（`t_gone - t_fire`），容差 90 秒。
   实测 45 秒 / 45 秒（误差 0）、另一次 45 秒 / 42 秒（误差 3）。
3. **判据的"缺失"和"声明"要分开。** `installed` 漏了 `global`，F 没执行，配置里留下了临时路由；
   顺手 `git restore` 还原 → AM 立刻报
   `Loading configuration file failed ... no such file or directory`、`/-/reload` 返回 **500**、
   生效配置还是旧的那份。原因是 `alertmanager.yml` 是 `:ro` 的**单文件** bind mount，
   挂的是那个 inode；`git restore` 是"新文件 + rename"，inode 变了容器就指向一个已消失的文件，
   只能 `docker compose up -d --force-recreate alertmanager` 重新绑定。所以脚本还原一律**原地写**
   （`open(path, "wb")` 截断同一 inode），且"热加载 200"之后还要再查一次 `config.original`。

顺带补的健壮性：`http()` 原来只 catch `HTTPError`，端口刚被 kill、监听没起来时 `URLError` 直接抛栈，
整个脚本崩在 A 前置；改成 `(URLError, OSError)` → 当成"没拿到"。`finally` 里除了把 `user-service`
拉回来，还在备份存在时还原配置——Ctrl-C 也不会把 AM 留在带临时路由的状态。

实跑 **6/6 通过、退出码 0、2 分 25 秒**。负向：把 `alert-forward.py` 副本的
`seconds = int((ended - started).total_seconds())` 改成 `seconds = 5999`，**D 依然绿**
（`持续：1 小时 39 分`，只要求有且 >0），E 立刻红
`✗ 算出 5940 秒，AM 里响了 45 秒，差 5895 秒——这是写死的还是算错了？`，5/6 通过 -
这正是 D 单独不够用的证明。

动到的文件：`scripts/verify-alert-span.py`（新增）、`README.md`（脚本清单 + 运行示例）、
`docs/TESTING.md`（新增一节）、`.github/workflows/build.yml`（集成验证 B 加一步，超时 32 → 38 分钟）。

### CI 验收（run 50711353992，提交 `4df42a8`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 0.9 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.0 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 38 | 25.8 分钟 |

整轮 27.0 分钟，三个 job 全绿。新加的「恢复页的持续时长」步 **122 秒**（本地 145 秒，
CI 上 scrape 更密所以快一点），「告警规则与路由」仍 77 秒。B job 从 37 步变 38 步、23.9 → 25.8 分钟，
离 38 分钟上限还有余量。

## 2026-12-20（第一百零八轮）：解除页和触发页长得一样，看不出"响了多久"

解除页除了标题两个字和 🟢，正文和触发页几乎一样，长列表里很容易被当成"又响了"。这轮给每条
resolved 的告警补一行 `持续：4 分 12 秒`（`startsAt` → `endsAt`，秒/分/小时/天 四档）。

三处不能凭直觉写：① **firing 的 `endsAt` 不是结束时间**，是"再评估一次的时刻"（评估时刻 +
`resolve_timeout`，永远在未来），拿它算会写出 `持续：1 分` 的假时长——只对 `status=resolved` 算；
② `endsAt` 早于 `startsAt` 也算不出来（AM 补 `resolve_timeout` 的边界、手工探针都会这样），
不写也不要写负数；③ **`POST /api/v2/alerts` 带 `endsAt` 时，AM 会把 `startsAt` 也写成那一刻**，
实测落盘 `startsAt == endsAt == 2020-01-01T00:00:00Z`，探针的恢复页必然是 `持续：0 秒`——塞
"5 分钟前的 startsAt"也没用，真实时长只有真规则给得出。

所以断言分两层：`verify-alert-forward.py` 加 O 项用合成载荷验格式（14 → 15 项）；第 8 节用本轮
真实的解除页验"这行真写出来了、格式对"（20 → 21 项）。实跑 21/21、退出码 0、**93 秒**；
适配器单测 15/15。负向：`duration_text()` 直接 `return ""` → 只红
`✗ 恢复页里没有「持续：N 秒/分/小时/天」——值班的人只能自己去减 startsAt 和 endsAt`，20 通过 1 失败。

**顺手修掉接收端同一类毛病**：`alert-sink.py` 也是 `ThreadingHTTPServer`，日志里能看到
`[sink] resolved A[sink] resolved B` 这种两页拼一行（上一轮只在适配器那边加了锁）。改成同样的
`SAY_LOCK`（整条含换行一次写出去），跑完 `grep -c "resolved.*\[sink\]"` 为 0。

### CI 验收（run 50624649237，提交 `8e2e0b1`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.0 分钟 |
| 集成验证 A · 业务链路 | 44 | 17.5 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37 | 23.9 分钟 |

整轮 25.0 分钟，三个 job 全绿；「告警规则与路由」步 **77 秒**（21 项，比上一轮多 2 秒——
多出来的那条只是在第 8 节已有的等待里顺手核一次恢复页，没有新增等待）。

## 2026-12-20（第一百零七轮）：同一次故障被拆成两页，两条消息长得一模一样

分组键是 `[alertname, application, instance]`，同一条规则在两个服务上响，AM 就拆两页推过来。
适配器每页各发一条消息——可两条消息的头行都是 `【告警触发】共 1 条`：值班的人看不出这是同一次
故障的两页、还是两次不相干的故障，也看不出哪页对应哪个服务。

这轮把头行补上分组身份：新增 `group_tag(payload)`，从 `groupLabels` 里跳过 `alertname`（跟正文
第一行重复）、值截到 40 字符，拼在"条数 + 截断提示"之后——

```text
【告警触发】共 1 条 · application=yichen-order-service · instance=page-1797766411-92064-order
```

顺序不能反：`共 N 条（另有 X 条超出上限未列出）` 是既有断言的判据，分组身份只能挂在它后面。
飞书与钉钉两条渠道都改了；`verify-alert-forward.py` 加 N 项（13 → 14），第 7 节做端到端
（18 → 20 项）。实跑 20/20、退出码 0、**91 秒**；适配器单测 14/14。

**顺手修掉一个真 bug**：第 7 节第一次跑就红在 `应该收到 2 次 firing、每次 1 条，实际 1 次`，而日志里
明明有两页——两页同时进来，`ThreadingHTTPServer` 的并行 handler 把 `print` 的"正文 + 换行"
两次 `write` 撞在一起，拼成了 `收到 firing 1 条[forward] 19:31:36 收到 firing 1 条`，第二条的标题
还被塞进第一条正文的尾部。改成 `SAY_LOCK` 锁住 stdout、整条含换行一次写出去。这不是为测试改日志：
真出事时，值班的人就是靠这几行判断哪一页发没发出去。

负向：让 `group_tag()` `return ""` → 只红
`✗ 分页标题不对：没有一条头行指向 order 那页的 instance；没有一条头行指向 payment 那页的 instance；`，
19 通过 1 失败。

### CI 验收（run 50620239795，提交 `a326481`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.0 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.0 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37 | 23.6 分钟 |

整轮 24.7 分钟，三个 job 全绿；「告警规则与路由」步 **75 秒**（20 项，比上一轮多 1 秒——
多出的第 7 节只塞两条探针、等 6 秒群推，比截断那节的两次热加载便宜）。

## 2026-12-20（第一百零六轮）：`truncatedAlerts` 一直只在手写 JSON 里出现过

适配器的 `truncated_count()` 读载荷里的 `truncatedAlerts`，`verify-alert-forward.py` 里也有一条用例
喂着 `{"truncatedAlerts": 2}`——可那个字段同样是**手写**的。真实 AM 只在"这一页被 `max_alerts`
截过"时才写它，平时根本没有；字段名读错（`truncated_alerts`、`truncated`）时它静默返回 0：
群里照常收到一页，被截掉的那几条谁也不提，值班的人以为"一页就这些"。

这一轮把"被截断"造出来：第 6 节备份 `alertmanager.yml`，给 `group-bot` 的 webhook 临时加
`max_alerts: 1`、热加载，塞两条**分组键相同、只有 `pod` 不同**的 `YichenTruncProbe`（`pod` 只影响
fingerprint、不进分组键），AM 压成一页只带 1 条、其余计数；断言适配器日志有
`收到 firing 1 条（另有 1 条被 Alertmanager 截断）`、群文案是 `共 1 条（另有 1 条超出上限未列出）`、
被截掉的 `probe-b` 没混进来；最后还原配置并断言生效配置里只剩默认的 `max_alerts: 0`。
断言 15 → 18 项，实跑 18/18、退出码 0、**77~99 秒**。

负向两条：① `max_alerts` 改成 `2`（两条都放得下，谈不上截断）→ 只红前两条，还原那条照绿，
16 通过 2 失败；② 把 `max_alerts: 1` **故意留在正式配置里**、脚本改的是 `/tmp` 副本 → 只红
`✗ 改完没还原：生效配置里还留着 max_alerts，以后每页都只发 1 条`，17 通过 1 失败。

**自己踩到的三个**：① 还原判据 grep `max_alerts` 永远命中——`config.original` 会把默认的
`max_alerts: 0` 也序列化出来，只能比 `max_alerts: 1`；② 上一轮遗留的 resolved 通知会晚到
（AM 在没人收时重试投递），第一次跑直接在上面判绿、`0s`、状态还是 resolved，而这一轮的 firing
根本没发——判据必须限定 `收到 firing 1 条（…）`，文案断言还要带本次运行特有的 instance
（塞进 `summary`）；③ 想在 POST 前 `: > "$ADAPTER_LOG"` 清空重来，但适配器是用 `>` 起的、写偏移
停在老位置，截断后继续往老偏移写，前面 2KB 全是 NUL，`grep` 当二进制、`grep -c` 回 0，两条断言
一起红——改成记字节数 + `tail -c +$((LOG_MARK+1))`。

### CI 验收（run 50613470903，提交 `d801f18`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.1 分钟 |
| 集成验证 A · 业务链路 | 44 | 17.9 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37 | 23.4 分钟 |

整轮 24.7 分钟，三个 job 全绿；「告警规则与路由」步 **74 秒**（18 项，比上一轮多 29 秒：
多了一次"加 max_alerts 热加载"、一次"造截断 + 等 5s 群推"、一次"还原热加载"）。

## 2026-12-20（第一百零五轮）：适配器验的是手写载荷，不是 Alertmanager 发的

`scripts/verify-alert-forward.py` 13 项全绿——飞书签名、钉钉加签、截断、注入压平、字符预算都验了。
可它喂给适配器的 JSON 是**手写的**：结构由人脑里的"AM 大概发什么"决定。真实 AM 多带
`receiver`/`groupLabels`/`groupKey`/`status`/`externalURL`/`truncatedAlerts`，`annotations` 的键
也是规则里怎么写就怎么来。字段名一旦对不上，适配器 `KeyError` 静默跳过，群里一条都没有。

这一轮让 AM **真推一条**到适配器：`alertmanager.yml` 启用 `group-bot` receiver（`http://host.docker.internal:9100/alert`、
`send_resolved: true`），在 `routes` 下加两条子路由——`bot="true"` → `group-bot`（`continue: true`、
`group_wait: 5s`）、`alertname=~".+"` → `local-sink` 兜底。脚本第 5 节起一个 `--dry-run --verbose`
的适配器（只翻译、不发群），塞一条带 `bot="true"` 的 `YichenBotProbe`，断言日志里有"收到 firing 1 条"、
有 summary 正文、有"已投递 feishu"，再断言本地接收端**也**收到同一份。断言 12 → 15 项。

实跑：15/15、退出码 0、**48 秒**。

负向两条：① `continue: true` → `false` → 只红 `✗ 本地接收端没收到带 bot="true" 的告警——路由写成
continue: false 了？`，14 通过 1 失败；② `group-bot` 的 url 改到死端口 `:9109` → 只红
`✗ 适配器没吃到或没读懂 AM 的载荷（日志尾 3 行：…）`，14 通过 1 失败。

**AM 语义实测（配置时最容易想错的）**：子路由命中后**父路由自己的 receiver 就不收了**，`continue`
只影响"继续看后面的兄弟路由"，不会回落到父路由——两条链路各收一份，必须靠子路由 `continue: true`
加一条 catch-all；负向匹配 `bot!="true"` 也接不住带 `bot="true"` 的告警（负向匹配器匹配"标签不存在"，
不匹配"标签有值但不是 true"），catch-all 用 `alertname=~".+"` 才对。

**自己踩到的三个**：① 在第 5 节里写"解除后 10 秒内状态变 resolved"——AM 按 `group_interval` 的节拍
（30s 一拍）处理告警，状态翻得比 curl 慢，实测红在 `状态还是 active`；改成第 5 节只解除、第 6 节
等 resolved 通知时顺手核对摘除，不加时间（走两条路由的告警要 ~50s 才摘掉）；② `cleanup` 忘了
`kill -9` 适配器，它会占着 :9100，下一轮第 5 节直接起不来；③ 子路由 `group_wait: 5s`、父路由 10s，
"两边都收到"的等待窗口得按慢的那条给，否则稳定假红。

### CI 验收（run 50581677036，提交 `58ce925`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.1 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.0 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37 | 22.7 分钟 |

整轮 23.9 分钟，三个 job 全绿；「告警规则与路由」步 **45 秒**（15 项，含起适配器 + AM 真推一条 +
等本地接收端也收到，比上一轮只多 1 秒——省下来的时间是"摘除核对"挪进了本来就要等的 resolved 窗口）。

## 2026-12-20（第一百零四轮）：告警里让人去看的那个接口，从来没人打开过

19 条规则的注解里散着 9 个 `GET/POST /internal/...`，是事故当下唯一的线索。这些路径从没被打过：
改名、挪服务、鉴权把整个 `/internal` 挡掉，配置都看着对，出事那天才发现是 404。

第 4 节从注解里抽出 `(方法, 路径)` 逐条真打：GET 带内部凭证真调、要求 200 且 `"code":200`；
POST **故意不执行**（重开死信、触发退款重试、恢复定时任务都会改真实状态），改用 `OPTIONS` 看
`Allow: POST` 验路由存在，再不带凭证 `POST` 一次要求 401。断言 11 → 12 项。

实跑：12/12、退出码 0，9 个入口全部可达（GET 走 :8204/:8205/:8203，POST 全部 401）。

负向：`stuck?maxAttempts=5` → `stuckk?maxAttempts=5` → 只红一条，其余 11 条照绿。

**自己踩到的三个**：① 抽取正则漏中文句号，`{orderNo}。` 把 `。` 一起吞进路径，而 `{orderNo}`
是自由变量，`probe。` 照样 200——假绿，字符类补 `。` 才对；② `/etc/prometheus/rules.yml` 是 `:ro`
单文件 bind mount，`docker cp` 报 `device or resource busy`、容器内 `cat >` 报 `Read-only file system`，
改规则只有一条路：改宿主文件 + `kill -HUP 1`；③ 注解里写着"当前 -Xmx384m"，可 compose 是 320m、
CI 是 256m，三处对不上——已改成按 `JAVA_OPTS` 描述，`rules_test.yml` 的期望文案同步。

### CI 验收（run 50577779125，提交 `03c91b8`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.1 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.9 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37 | 21.4 分钟 |

整轮 23.1 分钟，三个 job 全绿；「告警规则与路由」步 **44 秒**（12 项，9 个入口逐条真打，
比上一轮还快 1 秒——入口都在本机端口上，9 次 curl 加起来不到 1 秒）。

## 2026-12-20（第一百零三轮）：18 条按 application 分页的告警，有两条根本没这个标签

分组键是 `[alertname, application, instance]`，19 条规则里 18 条靠 `sum by (application)` 出标签。
可**从没有人验过这些规则真的带出 `application`**：promtool 只在写了 `exp_labels` 的地方较真，
而 19 条规则里有 2 条没有任何用例。

一查就找到两条：

- `YichenOrderSlow`：`histogram_quantile(0.95, sum by (le) (...))`——`application` 和 `uri` 一起被
  `by` 掉了。哪个服务慢、哪个接口慢，全说不出来，只会挤进 `application=""` 那一页。
- `YichenRateLimited`：`sum by (route)`——同上，只剩路由。

修：`sum by (le, application, uri)`、`sum by (application, route)`，注解改成
`{{ $labels.application }}` / `{{ $labels.uri }}` 指名道姓；给 `YichenOrderSlow` 补第一条用例
（order-service 的 `/orders` P95≈4.8s 要报、payment-service 同样 10 QPS 不报、流量停下自己解除），
用例组 24 → 25。

护栏两层：第 1 节加静态 lint（每条规则的 `by (...)` 标签列表里必须有 `application`，唯一例外是
抓 `up{...} == 0` 的那条）；第 3 节加端到端——塞两条同名真规则 `YichenJvmHeapHigh`（order-service /
payment-service），要求分两页、每页一条、`groupKey` 不同，随后解除并断言没留在 AM 里。断言 8 → 11 项。

实跑：11/11、退出码 0、46 秒。

负向（各只红一条）：
- `RULES=/tmp/rules-noapp.yml` 把 `by (le, application, uri)` 改回 `by (le)` → 只红 lint；
- `group_by` 去掉 `application` → 只红第 3 节，报
  `一页里挤了 2 条 YichenJvmHeapHigh（application=None）…groupKey 只有 1 个不同值`。

**自己写错的两个**：lint 第一版用 `"by (application" in expr` 做字符串匹配，`by (le, application, uri)`
里 application 排在后面，改好的规则照样判红；解除通知的等待第一版用 `grep` 搜**整份文件**里的
resolved，被第 3 节那两条自造规则的解除通知撞进来，等待提前结束、校验立刻判红。前者改成按标签列表
判成员，后者改成把校验函数本身当轮询条件（只看本次探针）。

### CI 验收（run 50574708437，提交 `5d9fc49`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.1 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.2 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37 | 21.7 分钟 |

整轮 22.9 分钟，三个 job 全绿；「告警规则与路由」步 **45 秒**（11 项，与上一轮同秒数：
多出来的两条断言被并行等待吃掉，没多花钱）。CI 上 promtool 用例是 25 组——用例文件跟着
`rules.yml` 一起进容器，改规则必须连着改用例，这一步替我们盯着。

## 2026-12-20（第一百零二轮）：探针从 AM 里消失了，可群里没收到"已恢复"

第一百轮把"探针清干净"钉住了，但那只是 **Alertmanager 自己的账**。`send_resolved` 一旦被
改成 `false`，故障恢复通知就静默消失：AM 里照样归零、上一轮的断言照样绿、群里永远等不到
那条"已恢复"。

先量时序（本地 `group_interval: 30s`）：`firing` 落盘后整 30 秒，`resolved` 到。

修：第三节加一条断言——解除后轮询落盘文件（`RESOLVED_TIMEOUT` 默认 90 秒），要求出现本次
探针的 `resolved` 记录，并验 `receiver`、载荷**顶层 `status`**、`endsAt` 非空且不是零时刻
（`0001-01-01T00:00:00Z` 是 AM 对"没有解除时间"的占位，`firing` 记录里就是它）。断言 7 → 8 项。

实跑：8/8、退出码 0，整轮 50 秒，那句打
`✓ 解除通知也推到了（status=resolved、endsAt 有值、receiver=local-sink，28s 内）`。

负向：`send_resolved: true → false` 热加载 → `7 通过 1 失败`，红的是
`✗ 解除通知不对：只有 firing（1 条），没有任何 resolved——send_resolved 被关了？`、退出码 1；
还原后复跑 8/8（`diff -q` 确认文件与备份一致）。

**自己写错的一次**：轮询写的是 `grep -q '"status":"resolved"'`，可落盘走 `json.dumps` 默认
分隔符，真实形态是 `"status": "resolved"`（冒号后带空格），grep 永远不中。断言最后仍绿，
因为后面的 python 又读了一遍文件——只是白等满 90 秒，日志里"93s 内"这个数字才漏的底。
改成 `grep -qE '"status"[[:space:]]*:[[:space:]]*"resolved"'` 后 28 秒返回。

### CI 验收（run 50569250847，提交 `26f818b`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.0 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.0 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37 | 23.9 分钟 |

整轮 25.1 分钟，三个 job 全绿；「告警规则与路由」步 **45 秒**（8 项断言，上一轮 16 秒）——
多出来的 29 秒就是等 `group_interval` 放行那条 `resolved`。CI 的 `group_interval` 与本地
同值（30s），所以这个等待是固定成本，不是抖动。

## 2026-12-19（第一百零一轮）：告警送到了，但它"长什么样"没人验

`verify-alert-rules.sh` 第二节的断言只有一句 `grep -q "$PROBE_INSTANCE" "$OUT"`：探针的
instance 出现在落盘文件里就算过。**载荷形态完全不管**——`route.receiver` 指向哪个 receiver、
`group_by` 分出的 `groupLabels` / `groupKey` 对不对，全靠"配置看起来是对的"。

这类故障很隐蔽：把 receiver 改个名（`route.receiver` 同步改、url 不动），告警照样送到接收端、
旧断言照样绿，但群机器人那边收到的可能是另一条路由的页，分组也可能从"一次故障一页"退化。

修：收到之后多验一条，从落盘 JSON 里挑出含本次探针的那条记录，比对 `receiver`（默认
`local-sink`，`RECEIVER=` 可覆盖）、`groupLabels.alertname`/`.instance`、`groupKey` 里的
`alertname="…"` / `instance="…"`、探针的 `status=firing`。断言 6 → 7 项。

实跑：正常 7/7、退出码 0，多出的那条打
`✓ 载荷形态对得上（receiver=local-sink、按 instance 分组、status=firing）`，整轮约 20 秒。

负向（各只红一条，投递那条始终绿）：
- receiver 改名 `local-sink-x` + 热加载 → `✗ 载荷形态不对：receiver='local-sink-x'，route.receiver 应该是 'local-sink'`，6 通过 1 失败、退出码 1；
- `group_by` 只留 `[alertname]` → `✗ …groupLabels.instance 不是本次探针（group_by 里丢键了？）；groupKey 里缺 instance="…"`；
- 两次改完都从备份还原、热加载、复跑 7/7（`diff -q` 确认文件与备份一致）。

**自己写错的一次**：第一版把 `receiver` 也算进 `groupKey` 的判据，健康的配置直接红。实测
`groupKey` 是 `{}:{alertname="YichenRouteProbe", instance="probe-…"}`——前半段是路由匹配器的
哈希，receiver 不在里面。断言得按数据的真实形态写。

### CI 验收（run 50489167499，提交 `ed45c8c`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.2 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.2 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37 | 23.7 分钟 |

整轮 25.4 分钟，三个 job 全绿；「告警规则与路由」步 16 秒（7 项断言，比上一轮多 1 秒）。
CI 里的 Alertmanager 用的是同一份 `alertmanager.yml`，receiver 也是 `local-sink`，
新断言在那里第一次跑就绿——不是只在我这台机器上对。

## 2026-12-19（第一百轮）：塞进去的探针，从来没人验过它清没清

`verify-alert-rules.sh` 的 `cleanup` 里有一句解除探针的 POST，带 `|| true`。
也就是说：**请求发没发成功、AM 认没认，从来没有人看过**。这轮先把它到底会怎样量出来，
再把"解除"提成一条断言。

### 先量：不清的探针会活多久

往本地 Alertmanager（`resolve_timeout: 1m`）塞一条不带 `endsAt` 的探针，每 10 秒看一次：

| 时刻 | `/api/v2/alerts` 里剩几条 | 它的 `endsAt` |
| --- | --- | --- |
| +10s ~ +50s | 1 | `startsAt + 60s` |
| +60s 起 | 0 | — |

也就是说 AM 会自己给补 `endsAt = now + resolve_timeout`，到点自动失效，**不是**一直挂着。
但在这 1 分钟里，接收端会额外收到一条 `status=resolved` 的推送（`send_resolved: true`）——
实测这一次跑下来接收端收到的是「1 条 firing + 到点失效产生的一条 resolved」。
生产上 `resolve_timeout` 常配 5m，这个窗口只会更长。

所以"没清干净"的真实后果不是"每小时重推"（这点我一开始在注释里写错了，按实测改掉了），
而是：多一条噪声推送、下一次跑的前置检查会看到"上次没清"。

### 改了哪些文件

- `scripts/verify-alert-rules.sh`：
  - 新增 `count_probes()` / `resolve_probes()`：从 `/api/v2/alerts` 里按 `alertname` 捞出所有
    同名探针（**任何 instance**，不只本次那条），按它们的 `labels` 逐条解除
  - 前置检查里先看有没有上次留下的探针，有就打印条数并清掉（`Ctrl-C`、超时被杀、
    CI 取消都会留下这种）
  - 新增第 3 节「收尾：探针不能留在 Alertmanager 里」：解除 → 轮询最多 10 秒 → 必须归零，
    否则判红并把残留的 JSON 打出来。通过数从 5 变 6
- `README.md`：脚本清单说明补"探针解除自检"

### 实跑

| 场景 | 结果 |
| --- | --- |
| 正常一轮 | 6/6，退出码 0，第 3 节 `✓ 探针已解除，Alertmanager 里没有残留` |
| 先塞 2 条老探针（不同 instance）再跑 | 前置检查打 `· Alertmanager 里还挂着 2 条上次的 YichenRouteProbe（上次没收尾），先清掉`，收尾仍 6/6、退出码 0 |

### 负向

把 `resolve_probes()` 改成空操作（副本 `scripts/.neg-rules2.sh`，同样跑完就删）：

```
== 3. 收尾：探针不能留在 Alertmanager 里 ==
  ✗ 还有 1 条 YichenRouteProbe 没解除（AM 要等 resolve_timeout 到点才清，期间会补推一条 resolved）
结果：5 通过，1 失败
```

退出码 1。顺带把注释里那句"repeat_interval 1h、每小时重推"改成了实测结论——写错的技术断言
比没写更糟，它会让下一个人按错误的因果去排查。

### CI 验收（run 50486161764，提交 `935cbe4`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.0 分钟 |
| 集成验证 A · 业务链路 | 44 | 17.0 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37 | 21.9 分钟 |

整轮 23.6 分钟，三个 job 全绿；「告警规则与路由」步 15 秒（6 项断言，比上一轮多 1 秒——
多的那一节就是"解除后轮询到归零"，CI 上第一次就归零，没有等到第 2 次轮询）。

## 2026-12-19（第九十九轮）：shell 那边的"接管"和"已启动"，一句真话都没有

上一轮结尾留的账：`verify-alert-rules.sh` 里"残留接收端就接管"这条分支，在本机从没实测过。
这轮实测，抓到一个**假绿**——而且它不是偶发，是会自己复现的那种。

### 现象

端口 9099 上留着一个接收端（写同样的落盘文件），跑脚本：

```
· 上一个接收端（pid 18029）没被清掉，已接管重启
✓ 已启动接收端（pid 18322，写 /tmp/yichen-alerts.jsonl）
✓ 接收端收到了这条告警（路由 + webhook 地址都通）
结果：5 通过，0 失败
```

`lsof` 一看，端口上答话的还是 **18029**。18322 早在 `bind` 时就死了（端口没放出来）。
也就是说：脚本说"已接管、已启动新接收端"，实际上一个都没做到；而路由断言仍然绿——
因为老进程写的是同一个文件，AM 推来的探针照样落盘。

**为什么 kill 没成功还继续走**：老版本 `kill -9 "$ex_pid"` 后面只 `sleep 1`，没有确认。
`kill` 失败（权限、进程卡在不可中断状态、容器内 namespace 不同）时，脚本毫不知情。
更糟的是 `cleanup` 里 `kill "$SINK_PID"` 杀的是一个**已经死掉的 pid**，所以老进程永远活着，
下一次跑又是同样的"接管重启"，每次都"成功"，每次都什么也没做。

### 改了哪些文件

- `scripts/verify-alert-rules.sh`：
  - 新增 `start_sink()`：起完轮询 `GET /`，**只有端口上答话的 pid 等于刚起的 pid 才算起来**；
    否则报出"起的 pid / 答话的 pid"并打印接收端日志尾行
  - 接管分支：`kill -9` 之后先 `kill -0` 确认老进程真死了，没死就直接判红退出
    （不往下跑，因为这一轮无论收到没收到都不可信）
  - 干净启动分支也走 `start_sink`（原来只 `curl` 一下，200 也可能来自别人）
  - 清空落盘文件写成 `: 2>/dev/null > "$OUT"`——顺序有讲究，`2>/dev/null` 写在后面时
    bash 报的是重定向本身失败、还没轮到重定向 stderr
- `scripts/alert-sink.py`：启动时先试写一次落盘文件，写不进去立刻退出（`return 2`）。
  原来是收到第一条才 `open(...,'a')`，路径错了它照样回 200，调用方要等 50 秒才"没收到"，
  然后报"检查 Alertmanager 的 receiver 地址"——查错方向从一开始就是歪的
- `README.md`：脚本清单说明补"接管/落盘自检"

### 实跑（四种情况，都在这台机器上跑过）

| 场景 | 结果 |
| --- | --- |
| 9099 空着 | 5/5，`✓ 已启动接收端（pid …）`，退出码 0 |
| 残留一个写同文件的接收端 | 5/5，先 `take over`（老 pid 确认已死），新 pid 核对通过，退出码 0 |
| 别人占着 9099、写别的文件 | 4 通过 1 失败，明确写着"pid=31779 写的是 /tmp/other2.jsonl"，**那个进程一根手指头都没动**，退出码 1 |
| 落盘路径不存在（`OUT=/nonexistent-dir/x.jsonl`） | 立刻红：`✗ 接收端没起来：起的 pid=31184，端口 9099 上答话的是（无人应答）` + 日志尾行 `[sink] 无法写入 …`，退出码 1 |

### 负向

| 手法 | 结果 |
| --- | --- |
| 把接管分支里的 `kill -9` 换成 `:`（副本 `scripts/.neg-rules.sh`） | `3 通过 1 失败`，红的是 `✗ 接管失败：老接收端（pid 28350）还活着，端口没放出来`，退出码 1 |
| 用改动前的脚本（`git show HEAD`）跑同一个残留场景 | `5 通过 0 失败`——**假绿**，就是本节开头那段 |

负向副本要放在 `scripts/` 下（脚本用 `BASH_SOURCE` 定位 `$ROOT`，挪到 `/tmp` 会找不到仓库），
跑完立刻删掉，别让它进 git。

### CI 验收（run 50483130198，提交 `afcfaa0`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.0 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.1 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37 | 22.2 分钟 |

整轮 23.5 分钟，三个 job 全绿；「告警规则与路由」步 14 秒（同为 5 项断言，
`start_sink` 的 pid 轮询在 CI 上第一次就对上，没有多等）。

## 2026-12-19（第九十八轮）：一条注解能伪造一个小节，100 条能顶穿长度上限

上一轮把"条数"这条线捋清了（AM 截断要说出来）。这轮问的是"内容"和"体量"：

- 注解是模板渲染出来的（`{{ $labels.instance }}` 这类）。**值里只要有一个换行**，就能在
  钉钉 markdown 里造出结构：`\n\n---\n\n` 是分节符，`\n## 某标题` 是标题，
  `\n> 另有 99 条超出上限未列出` 能把上一轮刚加的那行截断提示伪造成假的。
- 一页塞 100 条时，适配器照单全收。钉钉官方文档写明 markdown 的 `text` **最大 5000 字符**，
  超了直接拒收 → 适配器回 502 → AM 无限重试同一页，这一页永远发不出去。

两条都是"适配器对上游数据零处理"的同一个毛病。

### 先看现状，别自己吓自己

先确认今天会不会炸：`deploy/prometheus/rules.yml` 里 19 条规则的注解**全部是单行**
（`grep description:` 逐条看过，没有 `|` 块），`instance`/`application` 也都是主机名和服务名。
所以**现有规则不会触发**，这是个"加一条多行注解就中招"的隐患，不是线上事故。

但注入的效果是真的——把 `description` 写成 `第一行\n\n---\n\n## 伪造标题\n正常内容`
喂给旧适配器，钉钉正文里就多出一个 `---` 分节和一个 `## 伪造标题`：

```
详情：第一行

---

## 伪造标题
正常内容
```

长度也是真的：100 条带正常 description 的告警，不设限时钉钉 markdown 正文 **21699 字符**
（上限 5000）；默认渲染 20 条时 **4363 字符**，留了余量。

### 改了哪些文件

- `scripts/alert-forward.py`：
  - 新增 `flatten()`：标签/注解的值一律压成一行（换行、制表、连续空格归一）——
    结构只由代码决定，内容只能影响它自己那一行
  - 新增 `fit_alerts()`：两道闸。条数闸 `--max-alerts-per-message`（默认 20，0 = 不限）
    管"读不读得下去"；字符预算 `--max-chars`（默认 4500，0 = 不限）管"发不发得出去"
  - 超出预算的部分写成 `…还有 N 条未展开（本页共 K 条）`（飞书、钉钉都有）
- `scripts/verify-alert-forward.py`：11 项 → 13 项
  - L 内容不能伪造结构：注入换行/`---`/`##`/`>` 后，分节符必须仍是 `条数-1`，
    伪造的标题与截断提示不能出现在行首（**行首**是关键，见下）
  - M 100 条不顶穿 5000 字符：关掉条数闸只留字符预算，正文必须 ≤ 5000 字符、
    必须写"还有 N 条未展开"、必须写本页总条数
  - 新增 `BUDGET_PORT=9104`（多起一个 `--max-alerts-per-message 0` 的适配器）
- `.github/workflows/build.yml`：该步改名，加上「注入压平 · 字符预算」
- `README.md`：项数 11 → 13、脚本清单说明与运行示例同步

### 实跑

`13/13` 通过。两个负向各自只红一项：

| 手法（改 `/tmp` 副本） | 结果 |
| --- | --- |
| 去掉 `flatten()`（回到直接取原文） | 12/13，**只有 L 红**：`分节符 2 个，应该是 1 个` + `伪造出了标题行` + `伪造出了截断提示行` |
| `DEFAULT_MAX_CHARS = 0`（不限长度） | 12/13，**只有 M 红**：`正文 21699 字符，超过钉钉 5000 上限` + `100 条全展开了` |

### 一处我自己写宽的断言

L 第一版对飞书那条写的是子串匹配 `"另有 99 条" in text`——但注入内容压平后**本来就该**
作为「详情：」那一行的正文出现，于是断言把自己挡住了。改成看**行首**：只有行首出现
「另有」「…还有」才算伪造了一条独立提示。这也说明一件事：压平不等于让内容消失，
它只是让内容没法脱离自己那一行。

### CI 验收（run 50473292642，提交 `b585d68`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.0 分钟 |
| 集成验证 A · 业务链路 | 44 | 17.5 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37 | 23.9 分钟 |

整轮 25.2 分钟，三个 job 全绿；适配器步 3 秒（13 项、五个适配器 9100~9104、两个假机器人）。
步骤数仍然没变——L/M 挂在同一步里，只多占 3 秒。

## 2026-12-19（第九十七轮）：截断的那几条，适配器从来没提过

第九十六轮结束时留了一条没验的东西：`format_alert` 对缺字段的兜底（打 `-` 的那个分支）
一次都没被断言过。这轮顺着这条线往下挖，挖到的不是一个显示问题，而是一次**静默少报**。

Alertmanager 的 webhook receiver 有个 `max_alerts`（默认 0 = 不限）。一旦配上，AM 只把前 N 条
塞进 `alerts`，被截掉的数量单放在 `truncatedAlerts` 里。适配器的 `build_text` 只数
`len(payload["alerts"])`——于是 5 条告警被截成 2 条时，群里收到的是「共 2 条」，
另外 3 条**在人的视角里压根没发生过**。这不是文案不好看，是告警丢了。

### 先拿到真实载荷，再改代码

没把 `truncatedAlerts` 当文档里的一句话：在本地 Alertmanager 0.28.1 上把
`receivers.webhook_configs.max_alerts` 改成 2，热加载，然后 `POST /api/v2/alerts` 塞 5 条探针。

| 观测点 | 实测值 |
| --- | --- |
| 接收端（`alert-sink.py`）收到的 `alerts` 长度 | 2 |
| 同一份载荷的 `truncatedAlerts` | 3 |
| 载荷字段全集 | `alerts / commonAnnotations / commonLabels / externalURL / groupKey / groupLabels / receiver / status / truncatedAlerts / version` |
| 旧版适配器渲染出的首行 | `【告警触发】共 2 条` |

最后一行就是缺陷本身：截断的 3 条一个字都没提。洗完把 `max_alerts` 撤掉、reload，
核对 `config.original` 回到 `max_alerts: 0`（默认值会被 AM 重新序列化出来，
所以判据得看**值**，不是看字段在不在——这点也写进了 TESTING）。

### 改了哪些文件

- `scripts/alert-forward.py`：
  - 新增 `truncated_count()`（容忍 `null`/字符串/缺失，异常一律当 0 处理）与 `alert_list()`
    （`alerts` 不是 list 时返回 `[]`，别让 `len()` 直接抛）
  - `build_text()` 首行改成 `【告警触发】共 2 条（另有 3 条超出上限未列出）`；
    `build_dingtalk()` 正文在 `## 告警触发（2 条）` 之后补一行 `> 另有 3 条超出上限未列出（Alertmanager max_alerts）`
  - `format_alert()` 加固：条目不是 dict 时返回一行占位，`labels`/`annotations` 为 `null` 或字符串时当空 dict
    —— **单条坏数据不能把整批打成 500**，500 会让 AM 无休止重试同一页
  - handler 的日志同样带上截断数
- `scripts/verify-alert-forward.py`：8 项 → 11 项
  - I 缺字段兜底：只有 `alertname`+`status` 的告警要渲染成「实例：-　服务：-」，不出现 `None`，
    也不许凭空虚造「概要：」「详情：」行
  - J 截断提示：`alerts=2` + `truncatedAlerts=3`，飞书与钉钉**两个渠道**都必须写「另有 3 条」
  - K 坏条目不拖垮整批：`alerts` 里混进一个字符串，前后两条照常渲染，接口仍回 200
  - I/K 的 POST 都兜住断连（`RemoteDisconnected`），否则负向一崩，脚本自己先挂掉
- `.github/workflows/build.yml`：该步改名「群机器人适配器（飞书/钉钉文案 · 加签 · 截断 · 失败 502 · dry-run）」
- `deploy/alertmanager/alertmanager.yml`：在群机器人那段注释里写明 `max_alerts` 与截断提示的关系
- `README.md` / `docs/TESTING.md`：项数与用法同步，补「截断字段」「AM 的 config.original 是重新序列化的」

### 实跑

`11/11` 通过（约 3 秒）。三个负向各自只红它该红的：

| 手法（改 `/tmp` 副本） | 结果 |
| --- | --- |
| 换回第九十六轮的旧适配器（`git show HEAD:...`） | 9/11，**J 红**（`【告警触发】共 2 条`）、**K 红**（`HTTP 无响应`，整批被打死） |
| `truncated_count()` 恒返回 0 | 10/11，**只有 J 红** |
| `labels.get('application','-')` → `labels['application']` | 10/11，**只有 I 红**（`HTTP 无响应`） |

第一条负向值得记一笔：旧版不只是"少一句话"，一条坏数据能让整批告警连响应都没有——
AM 那边看到的是连接被断，会按失败重试，但这一页永远成功不了。

### CI 验收（run 50467945492，提交 `078cae1`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 0.8 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.1 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37 | 21.5 分钟 |

整轮 22.6 分钟，三个 job 全绿；适配器步 2 秒（11 项、四个适配器、两个假机器人）。
步骤数没有增加——是把原来那一步的断言从 8 项扩到 11 项，不额外占 CI 时间。

## 2026-12-19（第九十六轮）：钉钉那条路，从来没带过签名

第九十五轮把适配器验到 5 项，但那 5 项全在飞书这条路上。钉钉分支、`--dry-run` 分支
一次都没跑过——于是这轮一打开就发现：**`--dingtalk-secret` 这个参数根本不存在**，
配了加签的钉钉机器人从来没收到过 `timestamp`/`sign`，实际使用会直接回 `310000`
（keywords/sign 校验失败），而适配器只会把这条错误当普通响应打出来。

### 改了哪些文件

- `scripts/alert-forward.py`：
  - 新增 `dingtalk_sign()`：钉钉的算法与飞书**反过来**——消息是 `ts + "\n" + secret`，
    key 是 `secret` 本身（飞书是拼接串当 key、对空串做 HMAC）；时间戳要毫秒
  - `deliver()` 里给钉钉补签，`sign` 同样 `quote` 后再拼（沿用第九十五轮那条教训）
  - 新增 `--dingtalk-secret` / `ALERT_DINGTALK_SECRET`
- `scripts/verify-alert-forward.py`：5 项 → 8 项
  - F 钉钉 markdown：`msgtype=markdown`、标题带状态与项目名、正文 `## 告警触发（2 条）`、
    两条告警都在、条目间有 `---`、有 `**` 加粗
  - G 钉钉加签：`timestamp` 13 位（毫秒），`sign` 与脚本里**独立重算**的 HMAC 一致
  - H `--dry-run`：接口回 200/delivered=feishu，但假机器人侧新增 **0** 条
- `.github/workflows/build.yml`：该步改名（现在覆盖两家），超时仍 2 分钟
- `README.md` / `docs/TESTING.md`：用法补 `ALERT_DINGTALK_SECRET`，补两节算法对照

### 实跑

`8/8`，连跑两次都是 8/8。两个新负向各自只红它该红的那项：

| 手法（改 `/tmp` 副本） | 结果 |
| --- | --- |
| 钉钉不签名（`if ARGS.dingtalk_secret:` → `if False:`） | 7/8，**只有 G 红**：`URL 里缺 timestamp/sign` |
| `--dry-run` 也照发（删掉 dry-run 的早退） | 7/8，**只有 H 红**：`HTTP 200，机器人新增 1 条，命中=True` |

### 一处我自己写宽的断言

F 第一版要求钉钉的 `title` 里带「（2 条）」，实测是 `告警触发 yichen-cloud`。
条数在正文的 `## 告警触发（2 条）` 里，`title` 只用于会话列表预览——
**这是断言写宽了，不是实现有问题**，改成断言"状态 + 项目名都在"，并在注释里写明为什么。

### CI 验收（run 50445108507，提交 `c5e144e`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.1 分钟 |
| 集成验证 A · 业务链路 | 44 | 19.1 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37 | 21.7 分钟 |

整轮 23.1 分钟，三个 job 全绿；适配器步在 CI 上 3 秒（8 项、四个适配器、两个假机器人）。

---

## 2026-12-19（第九十五轮）：签名拼进 URL 时，`+` 变成了空格

告警链路前两段已经有实跑证据（落盘条数、分页结果），最后一段——适配器把 Alertmanager 的 JSON
翻译成群机器人要的格式——一直只是读代码。这轮补上，顺手抓到一个真缺陷。

### 一跑就挂的那一项

第一次跑，`C 飞书签名算得对` 报了这么一条：

```
[FAIL] C 飞书签名算得对 — sign 对不上（期望 xEmG68psfMRw 实际 xEmG68psfMRw）
```

期望和实际**长得一模一样**。原因是 base64 里有 `+`：`alert-forward.py` 把 sign 原样拼进 query，
另一端 `parse_qsl` 按表单规则把 `+` 解成空格——`lC6Y+IVab09o` 变成 `lC6Y IVab09o`。
飞书对不上签名会回 `19021 sign match fail`，机器人直接拒收。

**真机上这条只在某些秒出现**（sign 随机，取决于 base64 里有没有 `+`），属于最难查的那类。
修法一行：`urllib.parse.quote(sign, safe="")`。连跑三次正向，5/5、5/5、5/5。

### 改了哪些文件

- `scripts/alert-forward.py`：sign 整体转义后再拼进 URL（附注释说明 19021 的来历）
- `scripts/verify-alert-forward.py`（新增，5 项）：本地起假机器人（:9200）+ 两个适配器
  （:9100 正常、:9101 指向死端口），验文案、签名、恢复通知、投递失败的状态码；
  `FORWARD` 环境变量可指向副本，负向验证不必改真文件
- `.github/workflows/build.yml`：紧跟告警分组加一步（`timeout-minutes: 2`）
- `README.md`：脚本清单与运行示例

### 两个负向，各自只红它该红的

| 手法（改 `/tmp` 里的副本） | 结果 |
| --- | --- |
| 投递失败也回 200（`code = 502` → `200`） | 4/5，**只有 E 红**：`回了 HTTP 200：{"delivered": null, "error": "...Connection refused"}` |
| 只渲染第一条（`alerts[:1]`） | 4/5，**只有 B 红**：文案里缺第二条的规则名、概要、详情 |

第一个负向说的是最要紧的契约：**投递失败必须回 502**。回 200 等于告诉 Alertmanager
"已送达"，它不会重试，这条告警就凭空消失了——而接收端、日志、看板看起来全都正常。

### 写脚本时踩的坑

重建副本来做负向时写了 `open(p,'w').write(open(p).read().replace(...))`——**先截断再读**，
读到空串，副本变成 0 字节，适配器起不来，A 项红得莫名其妙。先读进变量再写。

### CI 验收（run 50439350299，提交 `d2209c5`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.0 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.4 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 37（新增 1 步） | 21.1 分钟 |

整轮 22.6 分钟，三个 job 全绿；新增的「群机器人适配器」在 CI 上 1 秒（本地 2~3 秒，
三组请求都是本机回环）。

---

## 2026-12-18（第九十四轮）：分组键里的 `instance` 是空的

第九十三轮在接收端看到"同一次 POST 里有 1 条告警"，当时把 1 当成"没拆页"的证据。
但那只验证了**一条规则**。真正没验过的是：分组键分得对不对。

`deploy/alertmanager/alertmanager.yml` 写的是 `group_by: [alertname, instance]`，而
19 条规则里只有 `YichenServiceDown`（`up == 0`）带 `instance`，其余 18 条全是
`sum by (application)`——**第二个键恒为空**，等价于只按规则名分组。

### 先说结论

用 Alertmanager 自己的 API 塞探针（不必等 Prometheus 算出来），修复前：

| 场景 | 结果 |
| --- | --- |
| 同一服务、同一条规则、两个接口 | 一页 2 条（`uri` 不参与分组，合并是对的） |
| **同一条规则、两个服务** | **一页 2 条**：`yichen-order-service` 和 `yichen-payment-service` 被揉进同一页 ← 这就是要修的 |
| 同一个服务、两条规则 | 两页（不同信号不揉，故意的取舍） |

一页里两个服务混着，值夜的人得自己挑哪条跟自己有关；而 `uri` 不在分组键里反而正确——
同一服务的两个接口合在一页说明的是同一件事。

### 改了哪些文件

- `deploy/alertmanager/alertmanager.yml`：`group_by` 改成 `[alertname, application, instance]`，
  并在键上写清三个键各自为什么在
- `scripts/verify-alert-grouping.py`（新增，6 项 A~F）：接管 9099 → 灌三组探针 →
  断言分页结果 → 验每条都带 `application` → 等探针过期、别污染后面的步骤
- `scripts/verify-http5xx-by-uri.py`：G 项文案里写死的 `group_by: alertname+instance` 改掉
- `.github/workflows/build.yml`：紧跟「告警真的推到了接收端」加一步（`timeout-minutes: 6`）
- `docs/design/alert-grouping.md`（新增）
- `README.md`：脚本清单与运行示例

### 修完

`6/6`：

```
[PASS] B 同服务同规则两个接口 → 一页 — 一页 2 条（uri 不参与分组）
[PASS] C 同规则两个服务 → 两页 — 两页各 1 条：yichen-payment-service / yichen-order-service
[PASS] D 同服务两条规则 → 两页 — 两条规则各一页，页里只有自己那条
```

负向不是另造的：**修复前同一个脚本就是 5/6，红的就是 C**。改完 `POST /-/reload` 再跑，
只有 C 从红转绿，其余项前后都绿。

真实链路没被这次改动带坏：`verify-alert-delivery.py` 仍 5/5（firing 87.1 秒、resolved 36.1 秒）——
`YichenServiceDown` 靠 `instance` 仍然每条一页。

### 写脚本时踩的三个坑

1. **探针被去重**：第一版用 `applications × alertnames` 的笛卡尔积、又拿 application 的
   下标去挑 `uri`，"两个接口"其实只生成了一条告警；Alertmanager 按指纹去重后只剩一条，
   断言把"本来就只有一条"读成"没合并"。两组维度都得逐条写出来。
2. **POST 次数不是页数**：`group_interval: 30s` 会把还没解除的组再推一遍，同一页出现三次很正常。
   脚本按"页里那几条告警的标签"去重。
3. **探针别用真实规则名**：三组探针共用一个真实 alertname 时会落进同一个分组键，
   分不清是谁多出来的页。分组引擎只读 `group_by` 里那几个标签，用 `YichenProbeGroup*` 形状一致。

### CI 验收（run 50293374912，提交 `aa7adb7`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.0 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.2 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 36（新增 1 步） | 21.3 分钟 |

整轮 22.5 分钟，三个 job 全绿；新增的「告警分组」在 CI 上 84 秒（本地约 75 秒，主要是等
`group_wait` 10 秒和探针 45 秒过期）。

---

## 2026-12-18（第九十三轮）：告警响了，可群里收到的是什么

第九十二轮证明这条告警会 firing、labels 指向 `/orders`。到此为止所有证据都来自同一个地方：
**Prometheus 自己的视图**——promtool 的输入序列、`/api/v1/rules` 的表达式和注解原文。

可运维实际看到的是 Alertmanager 推给接收端的那段 JSON：`summary` 渲染成什么样、
`description` 里的 `{{ $value }}` 有没有残留、告警解除时有没有第二条通知。这一层没有任何检查。

### 把断言挪到接收端

不新增 CI 步骤（一次整轮已经 21 分钟），而是塞进已有脚本的尾巴——那个脚本本来就要造 5xx、
等 pending、等自愈，接收端就在这时收到推送。开跑前先接管 9099 上的接收端并清空落盘文件，
避免读到上一轮残留的记录。新增三项：

| 项 | 断言 |
| --- | --- |
| G | 接收端收到本规则的 firing 载荷，并报告同一次 POST 里有几条告警 |
| H | `summary` 精确等于「yichen-order-service 的 /orders 持续报 5xx」；`description` 无 `{{`/`$value` 且带上了实际数值；`severity/application/uri` 三个标签都对 |
| I | 5xx 停后收到 `status=resolved` 的推送（带 `endsAt`） |

### 改了哪些文件

- `scripts/verify-http5xx-by-uri.py`：7 项 → 10 项。新增 `ensure_sink()`（接管旧接收端、清空
  `/tmp/yichen-alerts.jsonl`）、`load_records()`、`find_pushed()`；A 项扩成「准备」——先确认接收端
  就绪再记基线；末尾加 G/H/I
- `.github/workflows/build.yml`：该步名称改成「真响一次 → 载荷渲染 → 解除通知」，
  `timeout-minutes` 12 → 15（多两段 90/120 秒等待，正常路径实测仍约 5 分钟）
- `README.md`：脚本清单的项数与运行示例同步

### 两个负向，各自只红它该红的

| 手法 | 结果 |
| --- | --- |
| 把 `summary` 改成 `{{ $labels.application }} 5xx 太多`，`kill -HUP` 后重跑 | 9/10，**只有 H 红**：`summary 渲染成了 'yichen-order-service 5xx 太多'` |
| 把 AM 的 `send_resolved` 改成 `false`，`POST /-/reload` 后重跑 | 9/10，**只有 I 红**：`120 秒内没等到 resolved（send_resolved 是不是被关了？）` |

H 那个负向顺带说明一件事：模板写坏时 promtool 依旧全绿、`/api/v1/rules` 里也照样是「健康」，
它只是把字符串原样揣着；**只有接收端拿到的 JSON 能证明渲染过**。

### 实跑数据

| 项 | 结果 |
| --- | --- |
| 正向 | 10/10：49 个 503、order 侧 +46、firing `{application=yichen-order-service, uri=/orders}`、80 秒自愈、`summary='yichen-order-service 的 /orders 持续报 5xx'`、`resolved endsAt=2026-12-18T10:09:02.079Z` |
| 载荷条数 | 同一次 POST 里 1 条告警（`group_by: [alertname, instance]`）——网关那条 `UNKNOWN` 已被规则排除，没有拆成两页 |
| 耗时 | 本地约 5 分钟，比 7 项时多约 60 秒（两段等推送，正常情况立刻就有） |

### CI 第一次跑就红了：上一步留给下一步的孤儿接收端

本地 10/10、负向只红该红的那项，推上去第一轮 CI 却在**更靠后的**那一步红了：
`告警真的推到了接收端（触发 · 分组 · 解除）` 失败，而新加的 5xx 那步是绿的（3 分 47 秒）。

根因不在告警链路，在接收端的生命周期：

1. 5xx 脚本在 9099 起了一个接收端，退出时**没人收尸**——它继续占着端口，写 `/tmp/yichen-alerts.jsonl`；
2. 下一步 `verify-alert-delivery.py` 也起同端口的接收端，新进程 `EADDRINUSE` 直接退出；
3. 它的启动判定是「`urlopen` 拿到 200 就算起来了」——200 来自**上一步那个实例**，
   于是脚本以为成功，实际落盘文件是空的，B 断言「接收端没收到 firing」就红了。

本地能复现同一个机制，十秒就够：

```
$ python3 scripts/alert-sink.py --port 9099 --out /tmp/a.jsonl &   # 占住
$ python3 scripts/alert-sink.py --port 9099 --out /tmp/b.jsonl     # OSError: [Errno 48] Address already in use
$ curl -s http://127.0.0.1:9099/                                   # 依然 {"ok":true,"pid":<a 的 pid>}
```

两处都改了：

- `scripts/verify-http5xx-by-uri.py`：`ensure_sink()` 起完必须核对**应答的 pid 等于刚起的子进程**
  （对不上就是端口被别人占着），并在退出时清掉自己起的接收端
- `scripts/verify-alert-delivery.py`：`start_sink()` 同样核对 pid；发现占用者是 `alert-sink.py`
  就接管重起（不是就报出来、不动它）

### 修完的复跑

| 场景 | 结果 |
| --- | --- |
| 先留一个 `alert-sink.py` 占着 9099，再跑 `verify-alert-delivery.py` | 打印「9099 被上一次运行的接收端占着（pid 56410），接管后重起」，5/5 通过（firing 84.2 秒、resolved 12.0 秒） |
| 跑 `verify-http5xx-by-uri.py`（正向） | 10/10，结束后 `curl :9099` 拒连——端口真的还回去了 |

### 踩到的一个坑：AM 的 reload 不是 docker restart

`POST http://127.0.0.1:9093/-/reload` 返回 200 就能让新配置生效，不必重启容器（重启会丢当前告警状态，
负向验证反而变得不可信）。核对生效不能用「文件改了」当判据，要看
`GET /api/v2/status` 里 `config.original` 的原文——和 `rules.yml` 那轮的道理一样。

第一次改 `send_resolved` 时把缩进写成 `      - send_resolved: true`（多了一个列表符号），
`replace` 没匹配上、配置根本没动，脚本当然还是 10/10。**负向"没红"先怀疑改动没生效**。

### CI 验收（run 50283721696，提交 `a53af1e`）

上一轮 run `50275093530` 是红的那一次（B 在「告警真的推到了接收端」失败，5xx 那步本身 3 分 47 秒绿）。
修完之后：

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 0.9 分钟 |
| 集成验证 A · 业务链路 | 44 | 17.0 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 35 | 21.6 分钟 |

整轮 22.7 分钟，三个 job 全绿；`5xx 按接口报警` 这步 CI 上 3 分 47 秒（比 7 项时的 210 秒多约 17 秒，
两段等推送都几乎立刻满足），步骤超时 15 分钟余量充足。

---

## 2026-12-18（第九十二轮）：告警第一次真的响了

第九十一轮那条 `YichenHttp5xxByUri` 只有 promtool 的证据：算术对、`for` 到期对。
可它要回答的是"哪个接口在报 5xx"，答案来自 `uri` 标签——那个标签在 promtool 里是我自己写的字符串。

这一轮用现成的 503 通路（下单响应预算调到 1ms）把它点起来，第一次验证告警**身份**：
firing 的 labels 到底长什么样。

### 先跑出来的两个事实

同一批 503，两侧的标签完全不同：

| 位置 | 序列 | 计数 |
| --- | --- | --- |
| order-service | `uri="/orders"` | +48 |
| gateway | `uri="UNKNOWN"` | +48 |

网关把下游 503 原样回给客户端时，路由模板没落地，于是它自己也冒一条说不出接口的 5xx。
**如果不排除，一次故障会叫两遍，其中一遍毫无信息。**

### 改了哪些文件

- `deploy/prometheus/rules.yml`：`YichenHttp5xxByUri` 补 `uri!="UNKNOWN"`；
  窗口从 `[5m] for 5m` 改成 `[2m] for 1m`
- `deploy/prometheus/rules_test.yml`：第 25 组补"流量停了要自己解除"（24m 空）；
  第 26 组改成"零星不报 + UNKNOWN 必须静默"
- `scripts/verify-http5xx-by-uri.py`（新增，7 项）：造 503 → 指标带身份 → 规则健康 →
  firing 的 labels → UNKNOWN 静默 → 停流后自愈
- `.github/workflows/build.yml`：ops 里紧跟下单预算之后加一步
- `scripts/verify-alert-rules.sh`：接收端清理改成 TERM 之后补 KILL；下次跑若发现残留的
  同一个接收端，确认是 `alert-sink.py` 就由本次接管重启——不然复用它会让通过数从 5 变 4，
  看着像少了一项检查，其实是上次没死干净（第九十轮记过这个现象，这轮把它修掉）
- `docs/design/http5xx-alert-runtime-proof.md`（新增）

### 窗口为什么从 5 分钟收到 2 分钟

不只是"更快"：`[5m]` 下一阵密集 503（51 个）会被摊薄成 0.17/秒，**连阈值都到不了**，
`for: 5m` 更等不到——这条规则在真实故障里能不能响，取决于窗口和故障的时长是否匹配。
`[2m]` 下同样的 51 个是 0.4/秒，站得住 1 分钟 pending。

### 负向验证

| 手法 | 结果 |
| --- | --- |
| 去掉 `uri!="UNKNOWN"`，`kill -HUP` 后重跑 | 只有 E2 红：firing 里多出 `{application="yichen-gateway", uri="UNKNOWN"}` |
| 恢复后重跑 | 7/7 通过（原始用例那次，E/E2 同时绿） |

### 实跑数据

| 项 | 结果 |
| --- | --- |
| 正向 | 7/7：51 个 503、order 侧 +48、firing `{application=yichen-order-service, uri=/orders}`、60 秒后自愈 |
| 负向 | 6/7：同上但 E2 红，混进了 gateway 的 `UNKNOWN` |
| promtool | `SUCCESS`（19 条规则、24 组用例不变） |

### 踩到一个假绿

macOS 的 `sed -i ''` 是"写临时文件再改名"，**换 inode**。`rules.yml` 是单文件 bind-mount，
改名之后容器里那个路径直接消失：

```
level=ERROR msg="loading groups failed" err="open /etc/prometheus/rules.yml: no such file or directory"
level=ERROR msg="Failed to apply configuration" err="error loading rules, previous rule set restored"
```

Prometheus 保留旧规则继续跑，于是负向"通过"了——测的是没改过的那份规则。
唯一可靠的判据是 `/api/v1/rules` 里的 `query` 真的变了，而不是宿主文件变了。
改回来时也必须原地截断写（`open(p,'w')`）再 `kill -HUP`，必要时重建容器恢复挂载。

### CI 验收（run 50242675368，提交 `b3cdf35`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.0 分钟 |
| 集成验证 A · 业务链路 | 44 | 17.0 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 35（新增 1 步） | 22.6 分钟 |

整轮 23.9 分钟，三个 job 全绿；新增那步在 CI 上跑 210 秒（造 51 个 503 + pending + 自愈），
和本地 4 分钟一致。

**顺手把 B 的超时从 25 分钟抬到 32 分钟**：22.6 只剩 2.4 分钟余量，一次慢下来就会超时，
而超时是"容器被 kill"的坏失败模式。这一步也不能挪去 A——它和「下单响应预算」改的是同一个
Nacos 键，两个 job 并行会互相把对方注入的 `1ms` 恢复掉。

---

## 2026-12-18（第九十一轮）：数人头是手工做的，那就不是判据

上一轮把 25 个 `yichen_*` 指标手工数了一遍：10 个有规则、2 个是盲区，补了规则。但那次数人头
本身有两个问题：不可重复（下一轮加指标没人再数），且结论只活在 CHANGELOG 里，不参与 CI。

这一轮把它变成 CI 的一步，并顺手补上「5xx 说不出是哪个接口」——总量规则只知道
"order-service 在冒 5xx"，运维要的是 `/orders/{orderNo}` 这个模板。

### 改了哪些文件

- `deploy/prometheus/metric-coverage.yml`（新增）：9 条白名单，每条写清"为什么不设规则"
  （累计量、抖动量、诊断量、被别的规则覆盖的派生量）
- `scripts/verify-metric-coverage.py`（新增，6 项）：声明集合 / 有样本集合 / 规则引用 / 白名单四方比对，
  另查 `uri` 模板基数（按接口分组的前提）
- `deploy/prometheus/rules.yml`：`yichen-api-quality` 组新增 `YichenHttp5xxByUri`
- `deploy/prometheus/rules_test.yml`：第 25、26 组（按接口定位 / 零星 5xx 不报 + UNKNOWN 也要能指出来）
- `.github/workflows/build.yml`：B 的停摆告警步骤之后加一步指标覆盖审计
- `docs/design/metric-coverage-audit.md`（新增）

### 为什么按 `application + uri` 分组是安全的

`uri` 标签是路由模板而不是原始路径——这点必须验，否则一条告警能生出几万个序列。
线上实测：`count by (uri)` 20 个模板、`application + uri` 28 个组合，上限设 60。
脚本 F 项每次都查，超了就红；这条检查今天不会响，它的作用是哪天有人把原始路径塞进标签时先炸。

### 阈值取 0.2/秒的理由

占比规则（`> 0.05`）对总请求量敏感：小流量服务冒 3 个 5xx 就 100%，大流量服务冒 300 个才 5%。
按接口分组后要的是"指路"，所以用绝对速率 0.2/秒 ≈ 5 分钟 60 个失败，`for: 5m`。
两条并存：占比负责"要不要叫人"，按接口那条负责"叫了人之后先看哪"。

### 负向验证

| 手法 | 结果 |
| --- | --- |
| 白名单拷到 /tmp 删掉「扫描条数」 | A、B 红（该指标既没规则也没登记），其余绿 |
| 白名单拷到 /tmp 加 `yichen_order_phantom_metric` | 只有 C 红（白名单指向不存在的指标） |
| `rules.yml` 拷到 /tmp 把 `runs_total` 写成 `runs_totals` | A/B/D 红，promtool 仍绿 |

第三条是这一轮最想记的：**改错指标名，算术全对，规则永远不响**——A 和 D 同时红，
恰好说明"指标有没有人看"和"规则指向的序列存不存在"是两件事。

### 实跑数据

| 项 | 结果 |
| --- | --- |
| 覆盖审计 | 声明 21 / 有样本 21 / 规则引用 12 / 白名单 9，六项全绿，0.5 秒 |
| promtool | `SUCCESS`；规则 19 条、用例 24 组 |
| 规则加载 | `kill -HUP` 后 `YichenHttp5xxByUri` health=ok、state=inactive |
| uri 基数 | 20 个模板、28 个 `application + uri` 组合（上限 60） |

### 踩到一个假红

`/api/v1/label/__name__/values` 会保留约 5 分钟已消失的名字：负向验证时把指标名改成 `_v2`
跑过一次，接口里就留着 `yichen_order_stock_release_stuck_v2`，脚本把它当"没人看的新指标"报红。
改成 `count by (__name__) ({__name__=~"yichen_.*"})` 后，只认真有样本的名字。

### CI 验收（run 50231116077，提交 `577d5c0`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.2 分钟 |
| 集成验证 A · 业务链路 | 44 | 17.4 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 34（新增 1 步） | 14.9 分钟 |

整轮 18.9 分钟，三个 job 全绿。新增那步在 CI 上也是 1 秒内完成——脚本本地 0.5 秒，
四次查询都是 Prometheus 即时计算，不做轮询。**0 秒不等于跳过**：连不上 Prometheus 会直接抛异常变红，
A~D 四项的结论也都来自这次查询。

---

## 2026-12-18（第九十轮）：计数器加了三轮，还是没有告警去读它

`InventoryReconcileJob` 里那个计数器的注释写着"计数器就是给这种情况用的"——第七十九轮
inventory 漏了 `@EnableScheduling`、对账 56 分钟一次没执行、日志安安静静，所以补了
`yichen_inventory_reconcile_runs_total` 来让这件事可被发现。

三轮过去，它只被 CI 里的 `verify-reconcile-schedule.py` 读过，`rules.yml` 里一条规则都没有引用。
换句话说，那个坑在真实环境里仍然敞着：CI 每 20 分钟会发现，但没人会每 20 分钟看一次 CI。

顺手把线上 25 个 `yichen_*` 指标和规则做了次反向清点：只有 10 个被规则引用。15 个没人看的里，
两个是真盲区——`yichen_inventory_reconcile_runs_total`（对账停了库存会漂移）和
`yichen_order_stock_release_pending`（回补重试停了，`stuck` 永远是 0）。

### 改了哪些文件

- `deploy/prometheus/rules.yml`：新增组 `yichen-scheduler-liveness`
  - `YichenReconcileStalled`：`sum by (application) (increase(runs_total[30m])) == 0`，`for: 15m`
  - `YichenStockReleaseBacklog`：`max by (application) (yichen_order_stock_release_pending) > 0`，`for: 15m`
- `deploy/prometheus/rules_test.yml`：第 21~24 组（停摆要报 / 在跑不报 / 积压要报 / 秒级归零不报），
  其中第 23 组顺带断言 `YichenStockReleaseStuck` 仍为 0——那正是"重试停摆时终态指标救不了场"
- `scripts/verify-scheduler-alerts.py`（新增，5 项）
- `.github/workflows/build.yml`：B 里加一步，排在对账调度脚本之后（那时计数器一定涨过）
- `scripts/verify-alert-rules.sh`：把写死的"5 条规则"改成现数，用例组也现数
  （按 `alert_rule_test` 块数；注释编号历史上有跳号，按编号数会数错）
- `docs/design/scheduler-liveness-alerts.md`（新增）

### 为什么窗口定 30 分钟、`for` 定 15 分钟

对账默认 600 秒一轮，30 分钟 = 3 轮，`for: 15m` 再等 1.5 轮 → 停摆约 45 分钟后报警。
比"永远不报"好，但不算快；要更快得让 job 暴露 `last_success_timestamp`，而不是把 `increase`
窗口压到比节拍还窄——那样每两轮之间都会为 0，变成周期性误报。

窗口与节拍不匹配是真实风险：把 `RECONCILE_INTERVAL` 调到 15 分钟以上，30 分钟只容得下 1~2 轮，
一次正常抖动就误报。所以脚本 C 项直接读容器声明的节拍做除法，不指望人记住。

### 负向验证

| 手法 | 结果 |
| --- | --- |
| 规则拷到 /tmp，`runs_total` 改名成 `runs_total_v2` | 只有 E 红："规则引用的指标在线上不存在" |
| `RECONCILE_INTERVAL=1800s` 重建 inventory | 只有 C 红："30m 窗口只容得下 1.0 轮（节拍 1800s）" |

第二个是拿真实容器验的：改完后容器里 `RECONCILE_INTERVAL=1800s` 确实生效（`docker inspect` 可查），
恢复默认后 B 仍然是 3.0 轮上下。

### 实跑数据

| 项 | 结果 |
| --- | --- |
| promtool | 整份 `rules_test.yml` 一次 SUCCESS（18 条规则 / 22 组用例） |
| `verify-scheduler-alerts.py` | 全部通过；B = 30 分钟涨 3.03 轮 |
| Prometheus 线上 | `increase(runs_total[30m]) = 3.02`，`pending = 0`，规则加载后无 pending/firing |
| 告警状态 | 重建 inventory 期间 `YichenServiceDown` pending，25 秒后自行恢复（预期） |

### 顺手记下两件小事

第一件是脚本自己的计数：`verify-alert-rules.sh` 里那句"5 条规则按预期触发"，从规则只有 5 条时写下，
一路留到 18 条都没人改——一个用来证明别人没错的脚本，自己的输出是错的。

第二件是把脚本输出接到 `| head` 上：`head` 读够就关管道，脚本收到 SIGPIPE 提前退出，
它起的接收端 `alert-sink.py` 不会被清理。下一次跑会发现 9099 被占，走"复用已有接收端"分支，
通过数从 5 变成 4，看着像少了检查，其实是上一次没死干净。

### 顺手记下 promtool 的边界

`increase(x[30m])` 是**左开**区间 `(t-30m, t]`。写用例时按闭区间算，把"不该报"的时刻写成 45m，
结果 45m 时左端点已被排除、规则从 45m 开始 pending，用例当场红。差一分钟看着像小事，
但同一类误算正好会把误报窗口估错。

### CI 验收（run 50224077986，提交 `33cf8ec`）

| job | 步骤数 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1 分 29 秒 |
| 集成验证 A · 业务链路 | 44 | 17 分 46 秒 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 33（新增 1 步） | 17 分 41 秒 |

整轮 19.5 分钟，三个 job 全绿。新增那步排在「库存对账的定时任务真的在跑」（86 秒）之后，
自己只跑 1 秒——本地 `time` 测过 0.48 秒，因为 Prometheus 的 `increase` 是即时算出来的，
不需要像 `verify-reconcile-schedule.py` 那样等下一轮。**1 秒不是跳过**：它查了规则接口、
`increase` 数值、容器里的节拍、指标存在性，四条都是本地 HTTP / `docker inspect`。

---

## 2026-12-18（第八十九轮）：429 有状态码，但没有身份

上一轮拆分 job 时留下一条待查线索：`http_server_requests_seconds_count{status="429"}` 里
`uri` 是 `UNKNOWN`。这一轮先确认它不是"没数据"，而是"没身份"：

```
http_server_requests_seconds_count{application="yichen-gateway", status="429",
  error="ParamFlowException", uri="UNKNOWN", job="yichen-services"}
```

50 条 auth、20 条 order，序列确实在。但 `YichenRateLimited` 的描述写着"确认是攻击还是规则过紧
（GatewayRateLimitConfiguration）"——值班的人看到告警，既不知道是哪条路由，也没法判断该封 IP
还是该调阈值。这两件事的处理方向相反。

成因不复杂：429 不是业务返回的，是 Sentinel 的 SCG fallback 在路由模板落地**之前**写回的，
Boot 的 HTTP 观测那一刻确实不知道路径模板。所以修法不是改指标，是**让 fallback 自己报身份**。

### 改了哪些文件

- `yichen-platform/yichen-gateway/.../ratelimit/GatewayRateLimitMetrics.java`（新增）
  counter `yichen_gateway_rate_limited_total{route=...}`；`route` 取
  `ParamFlowException.getResourceName()`（路由模式下就是 routeId），回落到规则 resource，
  再取不到标 `unknown`——不静默丢样本。
- `.../ratelimit/CountingBlockRequestHandler.java`（新增）
  实现 Sentinel 的 `BlockRequestHandler`，先记账再按 `FallbackProperties` 渲染 429
  （状态码 / body / content-type 全部读配置，与内置版本一致）；记指标抛异常也不影响 429。
- `.../config/GatewayRateLimitConfiguration.java`
  `@Bean BlockRequestHandler` + `SmartInitializingSingleton` 最后接管一次；
  `yichen.gateway.rate-limit.identity-enabled=false` 可退回内置处理器（负向验证用）。
- `yichen-platform/yichen-gateway/src/test/.../GatewayRateLimitMetricsTest.java`（新增 7 例）
- `deploy/prometheus/rules.yml`：`YichenRateLimited` 改成
  `sum by (route) (rate(yichen_gateway_rate_limited_total[5m])) > 0.5`，summary 带 route。
- `deploy/prometheus/rules_test.yml`：429 正例换成两条路由（auth 2/秒要报，order 0.1/秒不报），
  反例同步换序列。
- `deploy/grafana/dashboards/yichen-overview.json`：429 面板改成 `sum by (route)`，
  legend `{{route}}`。
- `scripts/verify-ratelimit.py`：新增第 5 项"429 的路由身份"（counter 存在、两条路由都有记账、
  没有 `route="unknown"`），新增 `warm_up()`，order 压测 100→200 并发。
- `docs/design/gateway-429-identity.md`（新增）

### 只声明 bean 是没用的

`SentinelSCGAutoConfiguration` 的 `ObjectProvider<BlockRequestHandler>` 看起来就是官方留的口子，
但它先收编、紧接着 `initFallback()` 又覆盖：

```java
init()        → blockRequestHandlerOptional.ifPresent(GatewayCallbackManager::setBlockHandler)
              → initFallback()   // mode=response 且 response-body 非空时再 setBlockHandler 一次
```

本项目 `application.yml` 里正好配了 `fallback.mode=response`，所以 bean 会被静默盖掉——限流照常、
429 照常，只是身份又没了。改用 `SmartInitializingSingleton` 在所有单例初始化完之后再接管一次。

这个坑也是负向验证的靶子：把 `identity-enabled` 置 false，限流 27 + 79 个 429 全都正常返回、
响应体逐字节一致，**只有**身份那一项红：

```
✗ yichen_gateway_rate_limited_total 一条都没有：限流兜底处理器没接管，
  429 又成了没有身份的 UNKNOWN
```

### 单测抓到的两件事

- `FlowException.getRule()` 在 rule 为空时**自己** NPE（`rule.as(FlowRule.class)`），
  `if (x.getRule() != null)` 挡不住，调用那一刻就炸。改成 try 兜住。
- `MockServerWebExchange` 只 subscribe 不 `writeTo` 拿不到状态码：Sentinel 是
  `response.writeTo(exchange, context)` 才落盘的，测试必须同样走 writeTo。

### 顺手修掉脚本自己的边界抖动

`verify-ratelimit.py` 的 order 压测一直是 100 并发 / 50 QPS。100 个请求在本机要跑 1.4~2.2 秒，
跨 2 秒就等于"每秒 50 个以下"——全放行。网关刚重启时连跑两次都是 `{200: 100}`，
脚本报"限流没生效"，其实只是没热。改成热身一轮 + 200 并发，冷启动复测：

```
[order 路由（阈值 50 QPS）] 并发=200 状态分布={200: 100, 429: 100}
  route=yichen-order-service 已记账 115 次
```

### 实跑数据

| 项 | 结果 |
| --- | --- |
| `verify-ratelimit.py` | 全部通过；auth 31 个 429（401 9）、order 100/100 |
| counter 实样本 | `yichen_gateway_rate_limited_total{route="yichen-auth"} 31`、`{route="yichen-order-service"} 120` |
| 负向（identity-enabled=false） | 限流正常（27 + 79 个 429），身份项红，信息明确 |
| promtool | 20 组 SUCCESS |
| `verify-grafana.py` | 11/11；429 面板显示 `route` 维度的 0.62/s |
| 单测 | 293 → 300（网关新增 7 例） |

### CI 验收

run `50213748480`（`6d6df6a`）：三个 job 全绿，整轮 **20.1 分钟**。

| job | 步骤 | 耗时 |
| --- | --- | --- |
| 格式 + 静态检查 + 单测 | 8 | 1.1 分钟 |
| 集成验证 A · 业务链路 | 44 | 18.0 分钟 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 32 | 18.9 分钟 |

「网关限流」这一步在 CI 里 14 秒通过（压测量从 100 加到 200，只多花约 2 秒）。

---

## 2026-12-17（第八十八轮）：31.8 分钟没有瓶颈可优化，只能并行

上一轮把超时从 35 抬到 40，同时在 workflow 里写了一句"这是安全网不是目标，下一轮该砍步骤"。
这一轮就做这件事，第一件事是把 57 个步骤的耗时按顺序拉出来看：

```
159s 积压指标   156s 主动查单   124s 退款查单告警   120s 告警投递   89s 退款查单
 77s 死信队列    76s 等待健康     66s 对账调度       64s 查单公平性  63s 关单同步
```

最高 159 秒、排第 16 的 44 秒，平均每步 33 秒。**没有任何一步值得优化**——
时间都花在"等 30 秒指标刷新""等 60 秒重试任务""等 Kafka 重新起来"上，
把两步合并成一步只省两次进程启动（约 0.3 秒）。串行执行下 31.8 分钟就是这套用例的物理下限。

所以不是砍步骤，是**换执行结构**：拆成两个 job，各自跑在一台独立 runner 上、各起一套栈
（容器同名但在不同机器上，不冲突）。划分标准只有一条——**这一步会不会动基础设施**：

- `integration-business`（A，887 秒行程）：限流 / 冒烟 / 并发 / 竞态 / 缓存 / 对账 / 主动查单 /
  清单类接口 / 积压指标。全程绿灯路线，唯一扰动是停库存服务且脚本自己恢复。
- `integration-ops`（B，830 秒行程）：查单暂停与预算、DLT、promtool、Grafana、
  停 Kafka ×3、配置热刷新、outbox、容器体检、告警投递、对账调度、线程池隔离、
  退款查单告警、停 Redis。这些本来就只能排在后段（停 Redis 会毁掉后面一切；
  退款查单告警要重启 Prometheus 清空 TSDB，必须站在所有依赖抓取历史的步骤之后）。

两个实现细节：

- 环境变量用 YAML 锚点共享（`env: &integration-env` / `env: *integration-env`）而不是复制。
  两边一旦漂移，同一个脚本会在 A 绿在 B 红，排障时最容易被误判成"脚本坏了"。
- setup 的 6 步（检出 / JDK / 打包 / 建镜像 / 起栈 / 等健康）在两个 job 里各有一份——
  YAML 锚点不能往列表里追加，这是唯一必须重复的部分。收尾 3 步（导出日志 / 上传 / 清理）同理，
  但上传产物名改成 `container-logs-business` / `-ops`，否则两个 job 会争同一个 artifact 名。

job 级 `timeout-minutes` 定 25（上一轮那个 40 作废）：

- **A 18.1 分钟 / 44 步**
- **B 18.9 分钟 / 32 步**
- 整轮墙钟 **20.3 分钟**（含 verify 1.0 分钟），改前是 33 分钟

代价写在明处：runner 总时长从 31.8 涨到 38.1 分钟（两套栈各 172 秒启动），**多花 19% 的机器时间换 37% 的等待时间**。
对"每次 push 都跑"的流水线，这个交换是划算的。

拆分本身的风险不在脚本，而在"B 的某个脚本暗地里依赖 A 造过的状态"。本地验不了
（15.6G 内存跑不起两套栈），只能真跑：CI `50054194899` 两个 job 全绿。
另外用脚本比对了步骤并集——两个 job 的步骤名并集与原 job 完全一致，差集为空；
重复出现的 9 个恰好是 6 个 setup + 3 个收尾，没有别的重复。

### 拆分当场抓到一个"靠邻居活着"的脚本

第一次全绿的 `50054194899` 之后，只推了一次纯文档提交（`5e17cff`），CI 红了——
`集成验证 B` 的「库存对账的定时任务真的在跑」第 D 项：

```
D 对账水位已推进 — Redis 里 yichen:inventory:reconcile:cursor=None：一轮都没扫到流水
```

原因不是拆分写错了，是**这个脚本私底下依赖邻居留下的数据**：

- `findOrphanDeductCandidates` 的条件是「DEDUCT 且 `create_time < now-5min` 且 `id > cursor`」；
- 扫不到候选就直接 `break`，**水位一次都不会写**；
- 在旧的单 job 里，它排在「库存对账（孤儿流水清理）」后面，那位邻居造过流水，所以它每次都绿；
- B 是独立栈，前面没有任何步骤造过库存流水——于是 D 立刻红。

这类脚本的共同毛病：换一个执行顺序就红，而红的原因和它想验的事毫无关系。修法是让它自己造数据
（项目里其它脚本早就是这个范式）：插一条 `DEDUCT` 流水，并且**订单真的存在**
（对账对每条候选先问订单服务，存在就跳过、不动库存），只让水位前进。

修的过程中又踩了一次假绿，值得记下来：

- 第一版把流水 id 写死成 `9.15e18`（"看起来很大的号"）。本地跑 D 绿了——**但绿的原因跟探针无关**：
  本地 cursor 早就被真实流水（雪花号 2.13e18）推过了，而 `id > cursor` 意味着我这条 9.15e17 的流水
  根本没被扫到。D 判的是 `cursor > 0`，只要水位本来有值就过。
- 那就改成"接近 BIGINT 上限"？那会把水位顶到天花板，之后所有真实流水都落在水位下面，
  对账从此不再处理任何东西——用一个更隐蔽的坏换掉一个假绿。
- 正解是**紧贴水位 +1**：`probe_id = max(cursor, MAX(id)) + 1`。雪花号单调递增，
  这一轮之后产生的流水依旧在水位之上；D 的断言同时收紧成 `cursor >= probe_id`，
  从"水位有值"变成"水位推到了我这条探针"。

复跑：`扫描=1 回补=0`，`cursor=2133499543145340931`（正好等于探针 id），商品 1002 的
`available` 前后都是 624——探针确实只推水位、不碰库存。
负向：把探针的 `create_time` 从"10 分钟前"改成 `NOW()`（达不到 5 分钟门槛，扫不到），
D 红在 `cursor=...931，探针 id=...932：这一轮没扫到任何流水，任务在空转`，其余 5 项照绿。

### 最终验收

CI `50066621835`（head `34b5d57`）三个 job 全绿：

| job | 结果 | 步数 |
|---|---|---|
| 格式 + 静态检查 + 单测 | 1.2 分钟 | 8 |
| 集成验证 A · 业务链路 | 17.4 分钟 | 44 |
| 集成验证 B · 调度 · 告警 · 故障注入 | 19.3 分钟 | 32 |
| **整轮墙钟** | **21.1 分钟** | — |

改前同一套用例 31.8 分钟（整轮 33 分钟）。**墙钟 −36%，代价是 runner 总时长 +19%。**

## 2026-12-17（第八十七轮）：告警的名字承诺了它做不到的事

（补记：上一轮的 CI 已跑完——`50038055898`，63 步、29.2 分钟全绿。距 35 分钟上限只剩 5.8 分钟，
所以这一轮**不新增 CI 步骤**，四项新断言全部并进已有的积压指标步骤里。）

（本轮 CI：`50046939451`，63 步、31.8 分钟全绿。积压指标那一步从约 90 秒涨到 159 秒——
四项新断言的代价是 69 秒，因为每项都要等服务侧的 30 秒刷新周期。
31.8 分钟距 35 分钟上限只剩 3.2 分钟：再随机慢一点就会在跑到一半时被整条 kill，
那时容器还堆着、清理步骤根本不会执行。所以 `timeout-minutes` 抬到 40，并在 workflow 里写清
这是安全网不是目标——下一轮该做的是**砍步骤**，不是继续加预算。）

上一轮收尾时做了一次全量核对：把 `rules.yml` 里的指标名跟线上
`/api/v1/label/__name__/values`（410 个）逐个比对，**没有一个是虚构的**；再把 11 个带标签的
选择器逐个 `count()`，只有 `{status="429"}` 和 `{status=~"5.."}` 是 0 条——但 `status` 标签
确实存在，只是此刻没有这类响应。指标层面没有硬伤。

于是换个问法：**名字里承诺的事，规则真的发现得了吗？** 两处对不上。

`YichenOrderEventOutboxDead` 叫「有发不出去的订单事件」，表达式是 `dead > 0`。
而 `dead` 只在**中继跑着、投递失败、重试用尽**时才涨（`OrderEventOutboxService` 里置
`DEAD` 的分支）。中继自己停了——线程没起、`enabled=false`、`@EnableScheduling` 漏掉，
第七十九轮真出过这事——`DEAD` 一个都不会涨，这条规则一声不响。**它最该生效的场景恰好是瞎的。**
更难看的是 `yichen_order_event_outbox_pending` 从第七十几轮就一直在暴露，从来没有规则用过它：
当初写规则的人只看了一眼「哪个数看起来更像故障」。

`YichenRefundUnsettled` 同理。它统计 `UNKNOWN + FAILED`，而 `RefundRetryJob` 停掉之后
单子停在 `REFUNDING`，既不是 UNKNOWN 也不是 FAILED。这是用户钱拿不回来的直接原因，
比悬单更该叫醒人，两个悬单状态一个都不占。

改动只有两处，都是加在现有机制里，没有新造东西：

- `RefundPersistService.countInflight()`：`REQUIRED + REFUNDING`。
  `RefundBacklogMetrics` 里加第二个 gauge `yichen_payment_refund_inflight`，
  和 `unsettled` **共用同一个 30 秒刷新**——同一张表的两半，分开刷新只会让看板上两个数对不上时刻。
- `rules.yml` 的 `yichen-business-backlog` 组加两条：
  `YichenOrderEventOutboxBacklog`（`pending > 0`，`for: 15m`）、
  `YichenRefundInflightStuck`（`inflight > 0`，`for: 30m`）。
  阈值取的是「正常业务的自然抖动之上」：pending 正常存在几十秒（中继 5 秒一轮），
  退款单 1 分钟内走完（重试任务 60 秒一轮），15 分钟 / 30 分钟不收敛就不是抖动。

`rules_test.yml` 补四组（第 17~20 组），其中两组是**反误报**，另有一组是这轮最想固定住的东西：
喂一条「pending 一直 1、dead 一直 0」的输入（就是中继停摆的形状），
断言 `YichenOrderEventOutboxBacklog` 第 16 分钟响、`YichenOrderEventOutboxDead` **在同一条输入下不响**。
后一条断言不是多余——它就是"这条规则看不见这种情况"的证据，写成测试以后不会再有人把
DEAD 规则当成积压告警用。

实跑验证扩在现有脚本里（不新增 CI 步骤）：`verify-backlog-metrics.py` 从 8 项到 12 项，
新增的四项都要求指标**涨了还要能落**：

- I/J：插一条 `next_retry_time` 在 30 天后的 `PENDING` 事件（中继只捞 `<= now`，捞不走它），
  `pending` 从 0 涨到 1，Prometheus 也读到；把它标成 `SENT` 后回落 0。
- K/L：造一笔 `REQUIRED` + 一笔 `REFUNDING`（`attempts` 直接置到上限之上，
  `findRetryable` 要求 `attempts < maxAttempts`，所以不会被重试任务捞走，状态稳定停住），
  `inflight` 涨到 2，同时断言 `unsettled` **一点没动**。

K 里那个「unsettled 不动」不是顺手加的。如果 `inflight` 照抄了悬单条件，
两个指标就是同一个数换了名字，补上也没意义——所以必须有一条断言把两半钉开。

负向：把 `countInflight()` 的条件改成 `UNKNOWN + FAILED`（照抄错的），重建后跑脚本，
`K` 红在 `inflight 0.0 -> 0.0`，其余 11 项照绿。这也顺手暴露了它自己的盲区：
`L`（回落到基线）在负向场景下依然是绿的，因为坏版本本来就一直停在基线——
「能回落」永远证明不了「涨得对」，两者必须分开断言。还原后 12/12。

单测同步：`RefundBacklogMetricsTest` 从 2 例到 3 例（新增「两个指标互不覆盖」，并把
「刷新失败保留旧值」扩到同时检查 inflight），总数 290 → 291。

## 2026-12-17（第八十六轮）：`promtool` 全绿，但那条规则永远不会响

上一轮给"结果未知"的退款单补了自动查单，也补了指标
`yichen_payment_refund_query_total{result=...}`。这一轮回头查了一句
`grep refund_query deploy/prometheus/*.yml` —— 空的。自动查单是自己坏掉是静默的：
`YichenRefundUnsettled` 只会说"有悬单"，分不清是渠道还没定论，还是查单根本没跑。

**三种停摆要分开**：开关被关（`yichen_payment_refund_query_enabled == 0`，30 分钟内跑过也算异常）、
开着但一轮没跑（`runs` 30 分钟无增量）、跑得出错（`result=error` 或 `result=amount_mismatch`）。

- `yichen-services/yichen-payment-service/src/main/java/com/yichen/payment/metrics/RefundQueryMetrics.java`
  新增 gauge `yichen_payment_refund_query_enabled`，读 `yichen.payment.refund.query.enabled`。
  **刻意不受** `@ConditionalOnProperty` 约束 —— 它要报告的正是"这个开关被关掉了"。
  构造时先刷一次，之后每 30 秒刷（避免改配置后指标还是旧值）。
  配套 `RefundQueryMetricsTest` 2 例（默认 1；关掉变 0、打开回 1）。
- `deploy/prometheus/rules.yml` 新增组 `yichen-refund-query` 四条：
  `YichenRefundQueryEnabledOff`（30m, warning）、`YichenRefundQueryStalled`（5m, warning）、
  `YichenRefundQueryAmountMismatch`（1m, **critical**）、`YichenRefundQueryError`（5m, warning）。
  `Stalled` 用 `unless on (application)` 表达"开关开着、但计数器没动"。
- `deploy/prometheus/rules_test.yml` 追加第 13~16 组，含两条反误报：
  `refunded` 涨得再多也不许触发 `AmountMismatch`；`enabled=0` 时 `Stalled` 不许同时报
  （一条原因出两条告警，值班的人会以为是两个问题）。
- `scripts/verify-refund-query-alerts.py`（11 项）走真链路，不读表达式、不喂假序列。
- `.github/workflows/build.yml` 加一步（CI 62 → 63 步），放在 Redis 停机降级之前
  —— 它要重启 payment 和 prometheus，必须站在所有依赖抓取历史的步骤之后。

**这一轮真正的收获是一条"绿得可疑"的规则。** 规则的 `Stalled` 一开始写成
`increase(yichen_payment_refund_query_runs_total[30m])` —— 而服务根本没有这个指标名，
`runs` 是 `yichen_payment_refund_query_total` 上的一个 `result` 取值。
`promtool test rules` 照样全绿，因为我给它的输入序列用的就是那个虚构的名字：
**它只校验"表达式算得对"，不校验"这条序列在线上存在"**。这种规则的失败方式是永远不响，
正好是本轮要防的那件事。

所以验收脚本的第一件事不是断言告警响，而是拿 `rules.yml` 里出现的 `yichen_*` 名字去比对
`/api/v1/label/__name__/values`。负向验证：把这个错名字塞回去，只有这一项变红，其余全绿。

**第二个坑是"看到告警在 firing"可能是上一轮的。** 规则看 `increase(...[15m])`，
跑完一次之后那 15 分钟窗口里一直有增量。只重启 payment 不行（计数器重置在 `increase` 里
表现为"新值也算增量"），只重启 prometheus 也不行（新 TSDB 的第一条样本就是 4，同样算一次增量）。
脚本因此两边都重启，并确认 Prometheus 的 `startTime` 真的更新了——旧进程还没退干净时
`/-/ready` 也一样回 200，读到的是旧 TSDB。负向验证：把 `result="amount_mismatch"` 改成
`result="mismatch"`（指标名仍有效，所以上面那项不会报），D 组准时变红。

## 2026-12-17（第八十五轮）：退款"结果未知"是个死胡同，因为渠道从头到尾没被问过

上一轮的告警投递脚本第一次跑就撞见一条 `YichenRefundUnsettled` 在 firing——当时按 `alertname`
过滤绕过了它。这一轮回头看它：`yichen_payment_refund_unsettled{application="yichen-payment-service"} = 6`，
库里 6 笔 `UNKNOWN` 退款单，`update_time` 全是 `2026-12-12 16:33`，`fail_reason` 都是
「渠道超时 5000 毫秒」——已经响了 5 天。

**先查这 6 笔是哪来的。** 金额是 399 和 0.01 交替、40 秒内连续 6 笔，正好是 `verify-refund.py`
每轮建的两笔（全额 + 部分退 0.01）跑了三轮。它会全部判成超时，只能是因为当时 Nacos 里的
`yichen.refund.mock-delay-millis` 还留着上一轮 `verify-refund-timeout.py` 的 8 秒——
**一个脚本没还原配置，把后面三轮的退款全变成了 UNKNOWN，并且永久留在库里**。

但把这 6 行删掉只能治标。真正的洞在代码里：

- `RefundRetryJob` 的 `findRetryable` 只捞 `REQUIRED / REFUNDING`，看不见 `UNKNOWN`；
- `RefundService.execute` 碰到 `UNKNOWN` 直接拒绝（再打一次可能就是重复退款）；
- 唯一的出口是人工去渠道后台确认，再调 `POST /internal/refunds/{refundNo}/resolve`。

付款侧早就不是这么干的：`ChannelQueryGateway.queryPaid` + `PaymentQueryRunner` + `PaymentQueryJob`
让"回调丢了"的单能自己去问渠道把钱找回来。退款侧没有对应物，根因是
`RefundGateway.refund(refundNo, paymentNo, amount)` **返回 void**——渠道连"这笔退款的流水号"
都没回过我们，账本也没有，自然无从查起。告警的 description 写着"人工入口：GET /internal/refunds/unsettled"，
等于承认这件事只能靠人。

**设计取舍**（`docs/design/refund-auto-query.md`）：渠道只能给两种确定答案——退成了（带流水号
和金额）、退失败了。所以自动定性只认这两种；**"查不到"和"金额不一致"一律不动**，
因为凭"查不到"判"没退"就是重复退款。这和 `PaymentQueryRunner` 对"渠道说没付"的处理是同一个原则。

**动到的文件**：

- `MockRefundGateway`：改成**先记账、再慢返回**，并实现新的 `RefundQueryGateway`。
  顺序是这次的关键——渠道一旦受理钱就动了，后面的延迟只是"我们没听到"；先 sleep 后记账的话，
  超时打断时账本是空的，模拟出来的 `UNKNOWN` 永远只是"渠道没受理"，查单能定性这件事压根验不到。
  `mock-fail-times` 命中时不记账（渠道拒绝 = 钱没动）。
- 新增 `RefundQueryGateway` / `RefundTrade` / `RefundQueryRunner` / `RefundQueryJob`；
  `RefundPersistService` 加 `findUnknownOlderThan`（`UNKNOWN` 且悬了至少 `min-age-minutes`）
  和带落定说明的 `resolveUnknown` 重载（把"谁定的、依据什么"写进 `fail_reason`，
  以后翻出来能看出是渠道确认的还是人猜的）。
- 扫描按 `update_time` **倒序**，和付款侧正序相反：退款没有时间窗，正序 + limit 会让最老的一批
  查不到的单永久占住窗口——正是第八十轮在 `PaymentQueryRunner` 上踩过的坑。
- `POST /internal/refunds/query/run`、`POST /internal/mock-channel/refund-trades/{refundNo}`
  （脚本注入渠道结论用，和既有的 `/trades/{paymentNo}` 对称）。
- 指标 `yichen_payment_refund_query_total{result=refunded|failed|not_found|amount_mismatch|error|skipped}`。

**新增 `scripts/verify-refund-query.py`（12 项）**：造四笔 `UNKNOWN`，让渠道分别回
「成功（金额对得上）」「明确失败」「查不到」「成功但金额不一致」，跑一轮逐笔核对落点，
再核对指标分布、悬单数回落、第二轮扫描集收缩、以及自己造的数据自己删干净。

**实跑**：12/12。几个值得记下来的细节：

1. 基线不能取 gauge。服务刚重启时 `RefundBacklogMetrics` 还没刷过，gauge 初值是 **0**，
   而库里明明有 6 笔——拿它当基线，后面每一步都会算错。改成基线取库、再等指标追上它，
   顺带成了一条断言："指标与库一致"。
2. 定性为 `FAILED` **不会**减少悬单数。它只是把"不知道"变成"知道没退"，仍然要人重开，
   `YichenRefundUnsettled` 照样算它。所以 gauge 断言是"回落一位"而不是"回落两位"。
3. `docker exec` 里的 mysql 客户端默认 `character_set_client=latin1`，中文写进去读出来都是
   问号（`自动查单：渠道确认退款成功` → 13 个 `?`）。加 `--default-character-set=utf8mb4` 才正常。
   `mysql -N -B` 还会把行尾空字段连同 tab 一起被 `strip()` 掉，`refund_time IS NULL` 时结果少一列，
   改成用 `'-'` 占位。
4. Prometheus 15 秒才抓一次，跑完立刻读计数器读到的是上一轮的值。计数断言改成轮询等它涨上来。

**负向**：把 runner 里的金额一致性判断改成只判空（`trade.amount() == null`）再重建 payment，
12 项里 5 项立刻红——C（refunded 由 1 变 2）、G（`按错金额落定了`）、H（`amount_mismatch` 没涨）、
I（悬单数多落一位）、J。恢复后重跑 12/12。

**顺手收拾"清不掉"的那一半**：`scripts/verify-refund.py` 原来的收尾只还原 Nacos 和库存，
它造的三笔退款单留在库里。加了第 7 组断言「造的退款单都不是悬单」（红了会直接提示
"渠道延迟是不是没还原"），并在 `finally` 里按 `order_no` 精确删掉自己造的行。
历史上那 6 笔 `2026-12-12` 的残留已手工清掉，gauge 回到 0，`YichenRefundUnsettled` 不再 firing。

CI 在「退款 FAILED 能被重开」之后加了一步（6 分钟上限），变 62 步。

## 2026-12-15（第八十四轮）：告警链路只在"规则算得对"这一层被验过

上一轮记下了一条经验：**0 秒通过的校验等于没校验**。这一轮先按耗时把 CI 的 60 步排了一遍，
最短的两步是「并发抢购（20 并发抢 5）」和「退款 FAILED 能被重开」，都显示 0 秒。
查下来是虚警：前者 20 个请求并行发出、总耗时不足一秒；后者本地跑 4 秒，CI 的 Linux 原生
Docker 网络上更短——0 秒是取整，不是逻辑短路（脚本里没有任何"看到历史数据就直接通过"的分支）。
`verify-reconcile-schedule.py` 那种 0 秒才是真问题，因为它里面明确有等待逻辑。

**换个角度审计才有收获：问"这条断言在功能坏掉时会红吗"，而不是看它跑了多久。**
告警这块立刻暴露一个空洞：CI 里关于告警只有 `promtool test rules`，它验证的是**规则表达式
算得对**；而"Prometheus 真的评估了 → Alertmanager 真的分组了 → receiver 真的收到了 →
服务恢复后真的发 resolved"这四段，一段都没验。中间任何一段断掉（`alerting` 段写错、
receiver 地址不通、容器解析不到宿主），`promtool` 都照样是绿的。

仓库里其实有 `scripts/verify-alert.sh` 做这件事，但它假设服务由 `scripts/start-all.sh`
在本机以 jar 方式起（Prometheus 抓 `host.docker.internal:8203`、用 `stop-all.sh` 制造故障），
进了容器就抓不到 target，所以从来没进过 CI。

**新增 `scripts/verify-alert-delivery.py`**（容器版，5 项）：

- A 基线：Prometheus 里 inventory 的 `up=1`；
- B 停掉 `inventory-service`，接收端在 210 秒内必须收到 firing 的 `YichenServiceDown`；
- C Alertmanager 的 `/api/v2/alerts` 里也要有——用来区分"规则没命中"和"投递断了"；
- D 拉回服务并等 healthy，接收端在 150 秒内必须收到 `resolved`（验 `send_resolved`）；
- E 落盘内容抽查：`alertname` / `instance` / `severity` 都在，且 `instance` 指向 inventory。

**实测**：`B 87.1 秒`后收到 firing、`D 33.1 秒`后收到 resolved，5/5。
第一次跑 E 是红的：`缺 label: ['instance']（现有 ['alertname','application','severity']）`
——因为本地还有一条 `YichenRefundUnsettled` 在 firing，它先被投递、label 里没有 instance，
而 E 取的是"第一条告警"。这是脚本自己的 bug，改成按 `alertname` 过滤后正常。

**负向**：把 `deploy/alertmanager/alertmanager.yml` 的 receiver 端口从 9099 改成 9098 再重启
Alertmanager，结果 A、C 通过而 B、D、E 全红——`C 通过`正好说明链路断在"Alertmanager → 接收端"
这一段，而不是规则或 Prometheus 的问题。这种"红在哪一段"的定位能力，是拆成 5 项断言而不是
一个"端到端通不通"的原因。

`.github/workflows/build.yml` 在容器体检之后加了一步（8 分钟上限），CI 变成 61 步。
按本地实测（触发 87~90 秒 + 恢复 26~50 秒 + 解除 27~36 秒）预计总时长 23 → 26 分钟左右。

## 2026-12-15（第八十三轮）：0 秒通过的校验等于没校验

上一轮的 CI 全绿，但第 50 步「库存对账的定时任务真的在跑」**只用了 0 秒**。原因在脚本自己身上：
B 项的要求是 `yichen_inventory_reconcile_runs_total >= 1`，而栈已经跑了半小时、间隔两分钟，
这个计数早就几十了——脚本第一眼就满足条件，直接通过。于是它真正能证明的只有
"这个任务在过去的某个时刻跑过"，**"现在还跑不跑"从来没被验过**。要复现第七十九轮那种
"任务停了但没人发现"，这步正好会放过。

**改法**（`scripts/verify-reconcile-schedule.py`）：B 项从"计数 ≥ 1"改成"观察窗口内计数必须再涨一次"。

- 进入脚本时先记 `baseline`，然后在窗口内每 5 秒采样，直到 `runs_total > baseline`；
- 窗口不再是固定值，而是**从容器里读 `RECONCILE_INTERVAL` 推算**：`interval + 60` 秒。
  读不到才退回默认值。上限 660 秒——这个数字不是拍的：本地默认间隔 600 秒，
  窗口设成 300 秒就会在默认配置下必然误报（间隔比窗口还长，永远等不到下一轮）；
- 失败文案把"为什么这算失败"写清楚：`计数 ≥1 只能说明它过去跑过`。

`.github/workflows/build.yml` 的集成 job 注入 `RECONCILE_INTERVAL: 120s`，让 CI 的窗口落到 180 秒
（默认 600 秒的话这一步要等十分钟，35 分钟的上限吃不住）。脚本从容器读这个值，所以 CI 与本地
是同一套判定逻辑，只是窗口长短不同。

**实测（三种场景，都是真跑）**：

1. `RECONCILE_INTERVAL=120s` 重建，进程刚起（`runs_total=0`）：`0 → 1`，等了 61.6 秒
   —— 这是 initial-delay 60 秒后的首轮，5/5 通过；
2. 同一配置再跑一次，此时计数已非零：`1 → 2`，等了 108.4 秒 —— **这正是旧逻辑 0 秒通过的场景，
   新逻辑真的等满一个周期才敢说"在跑"**；
3. 负向：`RECONCILE_INITIAL_DELAY=3600s RECONCILE_INTERVAL=3600s` 重建（容器 healthy、
   `sched-*` 线程也在，只是不会再执行）：300 秒窗口内 `runs_total` 停在 0，B 项红，
   文案是 `任务已经不再执行，而「计数 ≥1」只能说明它过去跑过`。

恢复本地默认（间隔 600 秒）后再跑一次：窗口按 660 秒算，`0 → 1` 等了 56.6 秒，5/5 通过。
默认配置下不会误报，是被上面那个"窗口上限"当场救回来的——最初写 300 秒上限时，
这一点在本地默认配置下会红。

## 2026-12-15（第八十二轮）：把堆大小交给环境变量，让 CI 用更小的堆换内存余量

CI runner 只有 7G，本地 15 个容器的上限合计约 9G。上限本身不预留，但**实际占用**（堆 + 非堆 + 线程栈）
是照实吃掉的，所以真正能腾出余量的办法只有一个：让堆可在部署时下发。本地要留 320m 方便调，
CI 那边用 256m 换"机器慢一点也不随机 OOM"。

**改动三个文件**：

1. `deploy/docker-compose.yml` 三处参数化，默认值不变（`docker compose config` 逐项核对过）：
   - `x-java-env.JAVA_OPTS: ${JAVA_OPTS:--Xms128m -Xmx320m -Duser.timezone=Asia/Shanghai}`
   - nacos `JVM_XMS/JVM_XMX/JVM_XMN` 三个都改成 `${NACOS_JVM_XMS:-512m}` 这种带默认值的写法，
     并且 **`JVM_XMX` 默认引用 `NACOS_JVM_XMS`**：`${NACOS_JVM_XMX:-${NACOS_JVM_XMS:-512m}}`
   - kafka `KAFKA_HEAP_OPTS: ${KAFKA_HEAP_OPTS:--Xms256m -Xmx384m}`
2. `.github/workflows/build.yml` 集成 job 的 `env:` 注入 `JAVA_OPTS=-Xms96m -Xmx256m`、
   `NACOS_JVM_XMS=256m / XMX=384m / XMN=128m`、`KAFKA_HEAP_OPTS=-Xms192m -Xmx256m`。
   脚本里的 `$COMPOSE` 和硬编码路径都指向同一个文件、都继承 job env，所以
   `verify-warmup.py` 重建 payment 时用的也是小堆，不会出现"半个栈两套参数"。
3. `scripts/verify-container-health.py` 新增第 5 项 E。

**三个坑，都是实测踩出来的**：

- **只降 `-Xmx` 不降 `-Xms`，JVM 连端口都不监听**。第一次按 CI 值重建，nacos 直接
  `exited (1)`，日志最后一句是 `Initial heap size set to a larger value than the maximum heap size`
  ——`-Xms512m -Xmx384m`。`-Xms` 是预留、`-Xmx` 是上限，降上限不同时降预留，VM 初始化就退出。
  所以 nacos 三个变量必须一起给，yml 里也让 XMX 默认跟随 XMS（只覆盖 XMS 也不会炸）。
- **zipkin 是 Java 堆 OOM，不是 cgroup OOM**。本地跑了一小时零七分后 `Exited (3)`，
  日志是 `Terminating due to java.lang.OutOfMemoryError: Java heap space`，
  而 `OOMKilled=false`——内存存储默认保留 **50 万 span**，无界累积把 256m 堆吃干。
  修：`MEM_MAX_SPANS: ${MEM_MAX_SPANS:-50000}`。
- **属性名写错不会报错，只会安静地不生效**。我先写成 `-Dzipkin.storage.in-memory.max-spans=50000`，
  看起来完全合理，灌 322 个 span 后旧 trace 一个没少、也没报任何警告。翻镜像里的
  `zipkin-server-shared.yml` 才看到真名是 `zipkin.storage.mem.max-spans`（环境变量 `MEM_MAX_SPANS`），
  注释还写明"超过上限就淘汰最旧的 trace 及其 span"。改成 `MEM_MAX_SPANS=10` 重测：
  先灌 2 个 span 的 trace A 能查到，再灌 20 个后 A 立刻 404——属性确实生效了。

**体检第 5 项 E**（`-Xms` 不得大于 `-Xmx`）：读的是容器**声明的环境变量**
（`JAVA_OPTS` / `JVM_XMS,XMX` / `KAFKA_HEAP_OPTS`），不是运行中进程的参数——因为写反时容器
根本起不来，进程参数无处可读，只有声明值能说明它为什么退；容器在跑时再退回读 `/proc/1/cmdline`。
负向实测：`NACOS_JVM_XMS=512m NACOS_JVM_XMX=384m` 重建，体检 A、E 同时红，
E 的文案直接是 `yichen-cloud-nacos-1 -Xms512m > -Xmx384m`。这比只看 `Exited (1)` 再去翻日志快一个数量级。

**实测（本地按 CI 的小堆重建 9 个容器）**：`verify-container-health.py` 5/5（最高水位从
nacos 98% 降到 69%）、`smoke.py` 26/26、`verify-close-throughput.py` 3/3（200 单 27 秒）、
`verify-oversell.py` 5/5、`verify-order-list-nplus1.py` 5/5、`verify-trace.py` 8/8（36 span、五方同 trace）。
测完把本地恢复成默认 320m，`ps` 核对 order 的 `-Xms128m -Xmx320m`。

## 2026-12-15（第八十一轮）：内存上限是"随手写的数字"，而它决定了谁先死

上一轮体检暴露了一串水位：nacos `752/768MB（98%）`、mysql `500/512MB（98%）`、
payment `558/576MB（97%）`、order 也 ≥95%。`mem_limit` 是硬上限，**贴着顶就等于下一次 OOM**，
而历史上那批 `Exited (137)` 一直没找到来源。

**先取证，不猜**。三组数据：

1. 上限合计 `6528MB`，宿主可用 `15.6GB`——总量根本不缺，**缺的是"每一份给得对不对"**；
2. 采 1 分钟峰值：nacos 758、kafka 613、payment 571、order 559、mysql 508，
   七个 Java 服务 `-Xmx320m` 加非堆后普遍 426~571；
3. 三个没设上限的：prometheus（271）、grafana（384）、alertmanager（52）——
   和上一轮死掉的 zipkin 是同一类问题（无 cgroup 限制 → JVM 按宿主机算堆 → 最容易被内核挑走）。

**按"峰值 × 1.3"重设**（`deploy/docker-compose.yml`）：

| 服务 | 旧上限 | 实测峰值 | 新上限 |
| --- | --- | --- | --- |
| nacos | 768 | 758 | 1024 |
| kafka | 640 | 613 | 768 + `KAFKA_HEAP_OPTS: -Xms256m -Xmx384m` |
| mysql | 512 | 508 | 768 |
| 七个 Java 服务 | 576 | 426~571 | 704 |
| prometheus | 无 | 271 | 448 |
| grafana | 无 | 384 | 512 |
| alertmanager | 无 | 52 | 128 |
| redis | 192 | 40 | 128 |
| zipkin | 384 | 190 | 384（第八十轮刚定） |

`kafka` 那行是重点：镜像默认堆按宿主机算，`mem_limit: 640m` 只是"被压着"，
真正到高峰就是 137——显式给 `-Xmx384m` 才是把边界钉死。

**实测**：全量重建后体检 4/4，水位全部降下来——nacos 86%、order 77%、payment 74%，
不再有 ≥90% 的告警（脚本阈值同时从 95 调到 90，早一点看见）。`smoke.py` 26/26、
`verify-trace.py` 8/8 都正常。

**负向（两次，都能说明问题）**：

1. 把 alertmanager 压到 `16m`：跑起来占 `15.27/16MB（95.46%）`，体检打出
   `[WARN] 内存占比 >= 95%`——**贴顶能提前看见，不用等它死**；
2. 再压到 `8m`：`Exited (137)`、`OOMKilled=true`，体检两条同时红——A（容器未运行）和
   C（被 OOM 杀死）。**这就是历史那批 137 的样子**，负向不是编的，是复现的。

还有个反直觉的发现：把 inventory 的 `-Xmx` 写到 `1g` 而 `mem_limit` 只有 `288m`，
容器照样起来了（`-Xmx` 只是上限，不预留；`-Xms` 才预留）。所以"内存配置不一致"不一定当场死，
它会安静地跑到 98%，然后在某个高峰被内核挑走——**这比启动失败难查得多**。

## 2026-12-15（第八十轮补）：体检第一次运行，就在 CI 里抓到 zipkin 自己在死

新加的容器体检在 CI `49479032231` 第 51 步红，annotation：

```
A 全部容器在运行 — 已退出/未运行：yichen-cloud-zipkin-1(Exited (3) 2 minutes ago)
```

不是本地那台机器的问题，CI 上同样死。**为什么五十多个脚本从没发现**：链路追踪测试是第 10 步，
那时 zipkin 还活着；它是在二十多分钟后才退出的，而后面没有任何步骤碰它。

**根因**：`zipkin` 是 compose 里**唯一没有 `mem_limit` 的服务**。

容器没有 cgroup 内存限制时，JVM 按**宿主机**内存的 1/4 算默认堆——runner 上是 1.7G。
它一边收 span 一边涨，其它十几个容器都贴着各自的 `mem_limit` 在跑，内存一紧张，
内核 OOM killer 先挑"没有上限、也说不清占了多少"的那个。退出码 3 是 JVM 自己的退出，
不是 137，所以连"被 OOM 杀了"这个线索都没有。

**修法**（`deploy/docker-compose.yml`）：

- `mem_limit: 384m`；
- `JAVA_OPTS: -Xms64m -Xmx256m -XX:+ExitOnOutOfMemoryError`：把堆钉死，
  真撞上限就干脆退出（`ExitOnOutOfMemoryError`），让体检立刻抓到，而不是半死不活地拖着。

**实测**：重建后本地 `190MiB / 384MiB`（49%）、healthy；`verify-trace.py` 8/8
（36 个 span、五方服务同一条 trace），链路没被削掉。

**教训**：**"没有上限"不是安全，是最危险**。资源不设边界时，出事的顺序不是"它自己不够用"，
而是"别人先被它挤死，或者它被内核挑走"。这类问题只有"体检 + 时间"能抓到——
单次功能测试永远看不到。

## 2026-12-15（第八十轮）：容器悄悄死了，没有任何东西会说话

起因是上一轮的一个误判。对账校验在 CI 上红成"日志 5 轮，指标 1.0"，我第一反应是容器被
OOM 重启了，甚至准备去调 `mem_limit`。查下去才发现是 `verify-degrade.py` 自己
`compose stop inventory-service` 又 `start`——**被测试停过**，和"自己死了"完全不同，修法也完全不同。

顺着这个思路查本地，发现更离谱的一件：**`zipkin` 容器已经 `Exited (3)` 五个小时**。
没有任何脚本因此变红——链路追踪测试只在 CI 跑，本地这份坏掉半天没人知道。
"容器在跑"这件事，整套验证里居然没有任何一条断言在管。

**新增 `scripts/verify-container-health.py`（4 项）**，只看 `com.docker.compose.project=yichen-cloud`
标签的容器（不碰别人的 `yc-*`、`asura-*`）：

- A 每个容器都在 running —— 退出的容器等于这个能力已经没了
- B 有 healthcheck 的都 healthy —— running 不代表能用（`starting` 只告警不判负，那是瞬态）
- C `State.OOMKilled` 全为 false
- D `RestartCount` 全为 0

另外打印两条"值得看但不必判负"的信息：内存占用最高的三个容器（含上限百分比）、
每个 Java 服务的**启动段数**。后者正是上一轮那个红的解释：`docker logs` 跨进程累积，
Micrometer 不跨，段数 > 1 就必然"日志比指标多"。

**实测**：改动前跑，A 红——`yichen-cloud-zipkin-1(Exited (3) 5 hours ago)`，用的就是本地这个
真实坏掉的容器，不是造出来的；`docker compose up -d zipkin` 恢复后 4/4 绿。

**顺带暴露的内存水位（还没处理，下轮的活）**：nacos 752/768MB（98%）、mysql 500/512MB（98%）、
payment 558/576MB（97%）、order 也 >= 95%。`mem_limit` 是硬上限，撞上就 OOM——
历史上那批 `Exited (137)` 应该就是这里来的。

**CI**：新增一步（3 分钟），排在对账校验之后、outbox 保留期之前。

## 2026-12-15（第七十九轮补二）：`docker logs` 是跨进程的，Micrometer 计数不是（CI run 49453084305 第 50 步）

第 50 步（本轮新增的对账校验）红，annotation 这次一句话说清了：

```
E 轮数与指标一致 — 日志 5 轮，指标 1.0：计数器和实际执行不同步
```

**这不是计数错**。`docker logs` 累积的是**所有历史进程**的输出，而 Micrometer 的 Counter 活在
**当前进程**里。容器重启一次，日志就多一段"库存对账完成"，指标却从 0 重来。日志 5 轮 / 指标 1.0
意味着进程起过多次，当前这次只跑了 1 轮。

E 项本来是防"计数器涨了但任务没干活"，写法却把两个不同口径的数字直接比。改成：

- 按日志里最后一次 `Started InventoryServiceApplication` 切段，只用**当前进程**那一段的轮数比；
- 额外打印诊断：日志里的启动段数、容器 `RestartCount`——下一轮再出现类似数字，一眼能看出是重启。

**本地复现**（不用等 CI）：`docker restart` 一次 inventory，日志变成跨两段共 7 条、指标 1.0。
旧写法必红（7 vs 1），新写法 5/5，诊断行输出"启动段数 2，RestartCount 0"。

顺带这条也解释了另一件事：既然 CI 里这个容器重启过多次，它在本轮新增的对账负载下**不太稳**
（compose 里 `mem_limit: 576m`）。本轮先把"看得见"这件事做实，容器稳定性作为后续项。

## 2026-12-15（第七十九轮补）：让对账真跑，把别人的断言跑红了（CI run 49445776540 第 34 步）

第 34 步 `库存回补毒单能被重开并补成功` 红，annotation 只有两句有用的话：
`Process completed with exit code 1`、耗时 **1.0 秒**。同一次提交里前 33 步全绿。

**为什么看不出是哪一项**：这个脚本的 `bad()` 只 `print("[FAIL] ...")`，没有 `::error::`，
于是 GitHub 只把"进程退出码"记进 annotation，具体断言进了看不到的日志（匿名下载 `/logs` 403）。
**取证手段的缺失本身就是缺陷**——别的脚本早就有这一行，它漏了。已补。

**1 秒就失败**说明不是超时，而是某条断言瞬间不成立或 SQL 直接抛异常。而这一轮唯一的行为变化是：
**库存对账从"从不执行"变成"每 600 秒执行一次、启动 60 秒后就来第一轮"**，且它会把库里
积压的孤儿扣减流水**真的回补成库存**。前面几十个断言里有一批依赖"库存精确差值"，
后台一回补，差值就随机器快慢变化——这类红是时序红，改代码改不掉。

**第一次修法（走了弯路）**：以为是对账在后台回补、和"库存精确差值"类断言抢时序，于是
把首轮延后到 CI 20 分钟，校验步骤挪到最后。结果 `49448802623` 第 53 步
**cancelled（25.5 分钟）**——集成 job 的 `timeout-minutes: 25` 顶格了。

顺带看清一件事：上一次 job 只跑了 12.5 分钟，是因为第 34 步一红、后面 20 步全 skip 了。
**全绿时这一轮本来就要 24 分钟左右**，25 分钟的上限等于没有余量。

**最终修法**：

1. `verify-stock-release-reopen.py` 的 `bad()` 补 `::error::`——下次再红，annotation 直接写清哪一项。
   这是这轮最实在的收获：花了两轮 CI（约一小时）才意识到"看不懂失败"比失败本身更贵；
2. 对账首轮回到 **60 秒**：它只处理**老于 5 分钟**的流水（`MIN_AGE_MINUTES=5`），
   刚造的测试数据天然在保护区里，"抢时序"这个担心其实被这道门槛挡住了；
3. 校验步骤放回中段（outbox 保留期之前，约第 21 分钟处），不再指望"等到最后"；
4. 集成 job `timeout-minutes: 25 → 35`：给全绿的 24 分钟留出余量；
5. 保留 `deploy/docker-compose.yml` 里的 `RECONCILE_INITIAL_DELAY` / `RECONCILE_INTERVAL`
   （`${VAR:-60s}` 形式，**不用空串默认**，第七十八轮踩过空串覆盖默认值的坑），
   本地与 CI 都走默认值，需要调时才有把手。

**教训**：新增一个"会改数据"的后台任务，等于给所有既有测试加了一个并发的写者；
但更要紧的是**先让失败可读，再猜原因**。另外，超时上限要按"全绿时长"算，
不能按"上一轮红了、后面被 skip"的时长算。

## 2026-12-15（第七十九轮）：库存对账有 `@Scheduled`，却一次都没执行过

`InventoryReconcileJob` 写得很完整：分批扫孤儿扣减流水（BATCH 50、单轮最多 400 批、20 秒预算）、
跳过 5 分钟内的新流水、6 小时以上的放弃、水位存 Redis 续扫。但它挂在 inventory 服务里，
而 `InventoryServiceApplication` **没有 `@EnableScheduling`**。

Boot 里 `@Scheduled` 只是一段被调度器扫描的元数据；**没有 `@EnableScheduling` 就不会注册
`ScheduledAnnotationBeanPostProcessor`，连调度线程池都不会创建**，注解等于注释。

**取证**（不是"看代码觉得应该有"，是查运行时）：

1. inventory 容器 `Up 56 minutes`，`docker logs | grep -c 库存对账` = **0**；
2. `for f in /proc/1/task/*/comm; do cat $f; done` 里没有任何调度线程——对照 payment 有
   `sched-payment-1/2/3`，同一个 compose 文件里两个服务的差别就是启动类那一行注解；
3. `/actuator/threaddump` 在 inventory 没暴露（401/404），所以只能看内核线程名。

也就是说：这段时间里所有"扣了库存但订单最终没成交"的孤儿流水，一条都没被回补过。

**修法**：

- `InventoryServiceApplication` 加 `@EnableScheduling`，并在注释里写清这一轮为什么加；
- `application.yml` 补 `spring.task.scheduling`：`size: ${SCHEDULING_POOL_SIZE:2}`、
  `thread-name-prefix: sched-inventory-`——线程名带服务前缀，才可能在日志和 `/proc` 里认出是谁的；
- `yichen.inventory.reconcile.initial-delay` 从代码里的 600s 提到 60s（配置化）：刚发布的十分钟
  正是孤儿最多的时候，没必要空窗十分钟。

**顺手补的第二个缺口**：可观测性。原代码只在 `reconciled > 0 || skipped > 0 || abandoned > 0`
时才打日志，于是"任务在跑但没有孤儿"和"任务根本没跑"在日志里**都是安静的**——这次能发现问题
纯属运气（对比另一份代码才发现少了注解）。改成：

- 每轮无条件一条 `库存对账完成 水位 {}->{} 扫描={} 回补={} 跳过={} 放弃={}`；
- 三个 Counter：`yichen_inventory_reconcile_runs_total`（每轮都加，空轮也算）、
  `_scanned_total`、`_reconciled_total`。

`runs_total` 是关键：它是唯一能区分"在跑"和"没跑"的指标，且**不依赖有没有活干**。

**实测**：重建部署后 75 秒，`/proc` 里出现 `sched-inventory`（Linux `comm` 截断到 15 字符），
日志 `库存对账完成 水位 0->2132413504601464833 扫描=3050 回补=1 跳过=0 放弃=0`，
指标 `yichen_inventory_reconcile_runs_total{application="yichen-inventory-service"} 1.0`。

注意那个 `回补=1`：首轮就扫出 **1 条躺了很久的孤儿**，说明这个任务此前确实欠着账。

**验收**：新增 `scripts/verify-reconcile-schedule.py`（5 项），CI 新增一步（4 分钟）。

## 2026-12-15（第七十八轮补）：改了线程名前缀，把别人写的断言打红了（CI run 49436577334 第 26 步）

第 26 步红，annotation：

```
G 调度线程池分开了 — 只看到 [] —— 池大小 1 时清理卡住会连带停掉退款重试
```

**根因**：这条断言在 `verify-payment-feign-timeout.py` 里，从 `actuator/threaddump` 里筛
`threadName.startswith("scheduling-")`。本轮给 payment 加了 `thread-name-prefix: sched-payment-`，
线程名从 Boot 默认的 `scheduling-1/2/3` 变成 `sched-payment-1/2/3`，筛选结果为**空**。

断言本身没错（它就是该证明"三个定时任务各占一条线程"），错在把**框架的默认命名**当成了契约。
命名是我们自己会改的东西，断言应该认"配置后的样子"，并且对新旧两种前缀都宽容。

**修法**：`startswith("sched-payment-") or startswith("scheduling-")`。

**实测**：本地 `verify-payment-feign-timeout.py` 8/8，G 项输出
`sched-payment-1, sched-payment-2, sched-payment-3`。

**教训**：改一个"看起来只是日志美观"的配置（线程名前缀），也会打红靠字符串匹配写的断言。
凡是断言里出现框架默认值（线程名、默认表名、默认端口、默认日志文案），都要先想一句
"这东西是契约，还是我们随时会改的默认值"。

## 2026-12-15（第七十八轮）：七个定时任务挤一条线程 —— 中继卡住，关单跟着停

order 服务有 7 个 `@Scheduled`：超时关单（两个方法）、库存回补重试、outbox 中继、outbox 清理、
支付对账、两个指标刷新。Spring Boot 的 `@EnableScheduling` **只给一条线程**
（`spring.task.scheduling.pool.size` 默认 1），这些任务全排在同一条线上。

平时看不出问题——每个任务都是毫秒级。一旦 Kafka 不可达，`OrderEventRelayJob` 每条事件要等
`max.block.ms`（500ms），一轮最多 100 条、20 秒预算，接下来每 2 秒又是一轮：调度线程被整段占住，
`OrderTimeoutCloseJob` 一次都轮不上。用户看到的是"到点了单还挂着、库存也没还"。

**改了什么**

- `yichen-order-service/application.yml`：`spring.task.scheduling.pool.size: 4`、
  `thread-name-prefix: sched-order-`（原来日志里是 `scheduling-1`，分不清是定时任务还是别的）；
- `yichen-payment-service/application.yml`：池大小原本就是 3（三个任务各一条），这轮补上
  `thread-name-prefix: sched-payment-`，并把 3 提成 `${SCHEDULING_POOL_SIZE:3}`；
- `InternalOrderController`：新增 `GET /internal/orders/scheduler`，返回实测的
  `poolSize / threadNamePrefix / activeCount`——"yml 里配了"不等于"真生效"，脚本读这里；
- 新增 `scripts/verify-scheduler-isolation.py`（6 项）与 CI 第 51 步（`timeout-minutes: 6`）。

**为什么不是单测**：这件事的行为在容器里——线程池是 Boot 自动配置出来的，单测里手搓一个
`ThreadPoolTaskScheduler` 只能证明"我会 setPoolSize"。所以钉在实跑上，并且用两个互相独立的证据：

1. `/internal/orders/scheduler` 的 **activeCount 峰值**：4 条线程时中继与关单会同时在跑（峰值 2）；
   单线程时这个值的上限就是 1——负向不可能蒙过去；
2. 日志里的**调度线程名**：两条线程名同时出现，说明池子里真的有多条在干活。

**验收（本地实跑）**

- 正向两遍 6/6：停 Kafka → 灌 1200 条 PENDING 积压（每轮 100 条 × 500ms，够连跑十几轮）→
  下 50 单把 `create_time` 挪到 60 分钟前 → 50 单在 **34s / 37s** 内全部 `CANCELLED`（阈值 90s），
  `activeCount` 峰值 **2**，日志出现 `sched-order-1` 与 `sched-order-3`。
- 负向：`SCHEDULING_POOL_SIZE=1` 重建 order → 6 项里 **4 项红**：
  `91s 内只关了 0/50 单`、`峰值 activeCount=1`、`日志里只有 ['sched-order-1']`。
  这才是"中继把调度线程占死"的真实后果，不是理论担心。

**回归**：`smoke.py` 26/26、`verify-refund-retry-fairness.py` 7/7（payment 重建后三条线程名
`sched-payment-1/2/3` 都出现过）。

## 2026-12-14（第七十七轮补）：outbox 之后，`verify-mq-down.py` 的 offset 断言必然抖（CI run 49291094883）

第 45 步红，annotation 一行：

```
恢复后 offset 没增长：355 -> 355，事件没真正写进去
```

**根因**：这段断言写在第七十六轮之前，当时的路径是"下单线程里异步发事件"，Kafka 一恢复，
紧接着下一单的消息基本立刻可见。改成 outbox + 中继之后，两件事变了：

1. 下单 200 只代表**事件进了本地表**，真正投递由中继每 2 秒一轮完成——脚本恢复后下单、
   紧接着**单点**读 offset，几乎必然读到旧值；
2. 中继的重试预算是 2/4/8/16/32 秒共 5 次、**约 62 秒封顶**。这段"停 Kafka → 下 5 单 →
   等恢复"的耗时在 CI 上经常超过它，停服期间的事件早已转 DEAD，不会自己再补投。

**修法**（`scripts/verify-mq-down.py`）：

- 恢复后**轮询**等 offset 到 `基线 + 1`（45 秒），不再单点采样；
- 45 秒没涨就调 `POST /internal/orders/events/reopen`，再等 90 秒——DEAD 的人工出口本来就是
  设计的一部分（第七十六轮写进文档的边界），脚本不该假装它不存在；
- 最后**按单**断言停服期间那 5 单的事件全部 SENT。offset 只证明"至少有一条发出去"，
  钉这 5 单才算"一条不丢"。

**实测**：本地正向（自动补投 `offset 1931 -> 1938`、`{'SENT': 5}`）、兜底分支
（把首次等待改成直接返回基线、假装窗口错过 → `reopen` 后 `offset -> 1945`、`{'SENT': 5}`）、
负向（删掉这 5 单的 outbox 行 → 红 `停服期间 5 单的事件没有全部投递成功：{}`）。

## 2026-12-14（第七十七轮）：outbox 只涨不跌 —— 过期的已投递事件按保留期物理删除

第七十六轮把事件改成"同事务写表 + 中继补投"之后，每下一单就多一行 `t_order_event_outbox`。
PENDING 会自己变 SENT，SENT 却永远留着：一单一行，一年就是几百万行。表本身还查得动
（`idx_due` 只碰 PENDING），但备份、迁移、DDL 都会跟着变慢。这轮补上清理。

**改了什么**

- `mapper/OrderEventOutboxMapper`：新增 `purgeSentBefore(cutoff, limit)`，`@Delete` 写死原生 SQL
  `DELETE ... WHERE status='SENT' AND update_time < ? ORDER BY id LIMIT ?`；
- `service/OrderEventOutboxService`：`deleteSentBefore(cutoff, limit)` 改走上面这个方法；
- 新增 `job/OrderEventOutboxCleanupJob`：`BATCH_SIZE=1000`、单轮最多 5 批、时间预算 20 秒、
  默认保留期 7 天、Counter `yichen_order_event_outbox_cleaned_total`；`cleanupNow(int)` 给接口用；
- `controller/InternalOrderController`：`POST /internal/orders/events/cleanup?batches=5`，返回删掉的行数；
- `resources/application.yml`：`yichen.order.outbox.retention`（默认 `7d`）、`cleanup-initial-delay: 90s`、
  `cleanup-interval: 10m`；
- 新增 `scripts/verify-outbox-retention.py`（8 项）与 CI 第 50 步（`timeout-minutes: 3`）；
- 单测：`OrderEventOutboxCleanupJobTest` 7 个、`OrderEventOutboxServiceTest` +2 个。

**踩到的三个坑**

1. **`BaseMapper#delete` 不是删除**。实体基类带 `@TableLogic`，`mapper.delete(wrapper)` 被改写成
   `UPDATE ... SET deleted = 1`：行还在表里，保留期一过只是"看不见"，表该长多长还长多长，
   清理白做。所以换成原生 `DELETE`，并加了一条单测直接读注解里的 SQL 文本，钉住
   "必须是 `DELETE FROM`、不含 `deleted`、只碰 SENT、带 limit"。
2. **`environment.getProperty(name, Duration.class, 默认值)` 有环境前提**。单测里用
   `MockEnvironment` 直接抛 `ConverterNotFoundException`：转换器是 Boot 的
   `ApplicationConversionService` 注册的，普通 `Environment` 没有。一条"清理旧数据"的后台任务
   不该依赖这个，改用 `DurationStyle.detectAndParse`（和 `OrderCreateBudget` 一致），
   解析失败/零值/负值一律退回 7 天。
3. **Prometheus 的标签是 `application`，不是 `app`**。查询串写错标签不会报错，只是安静地返回空结果——
   脚本第一次跑 F 项红成 `0.0 → 0.0`，指标本身明明是 3。另外 Prometheus 是拉模型，清理完要等一次
   抓取才看得到新样本，脚本加了个最多 40 秒的轮询。

**验收（本地实跑）**

造 7 行探针：3 条 8 天前 SENT、1 条 6 天前 SENT（边界内）、1 条新 SENT、1 条 8 天前 PENDING
（`next_retry_time` 推到一年后，免得中继把它投出去）、1 条 8 天前 DEAD。

- 连续两遍 **8/8 通过**，约 20 秒：3 条 8 天前的行**从表里消失**（不是打标记）、
  6 天前 SENT 与新 SENT 都在、PENDING 仍是 `(PENDING, attempts=0)`、DEAD 还在、
  接口返回 `removed=3`、`cleaned_total` 3 → 6 → 9、第二次调用返回 0、
  `summary.sent` 与库里 `COUNT(*) WHERE status='SENT'` 一致（24 = 24）。
- 负向：把脚本拷到 `/tmp`，在清理前先自己删掉那行 PENDING（模拟"清理误删未发出事件"），
  C/D/G 三项立刻红，`PENDING 状态没被动过 — 期望 ('PENDING', 0)，实际 None`，退出码 1。

**边界（写在前面，免得以后误判）**

- 只删 SENT，PENDING / DEAD **永不动**：前者还没发出去，后者等人工重开，删掉就是真丢事件；
- 定时任务 10 分钟一轮、启动 90 秒后开始；单轮最多 5000 行 / 20 秒，清不完留给下一轮；
- 保留期看的是 `update_time`（最后一次状态变更），不是 `create_time`——一条 3 天前创建、
  今天才投出去的事件，从投出去那天开始算 7 天。

## 2026-12-14（第七十六轮补）：库存断言被"别人的补偿"污染（CI run 49279586369）

第 45 步 `verify-mq-down.py` 红，annotation 只有一行：

```
库存不对：104 - 5 次成功 应为 99，实际 109
```

**+5 而不是 −5**：五单都 200、日志里也有发送失败记录，说明 Kafka 确实停了、下单确实成功了，
但总库存反而多了 5 件。本地 6/6 不复现。

**根因**：断言写的是**全局库存增量**（`after == before - 成功单数`）。库存是所有任务共享的状态：
超时关单回补、毒单回补、对账补偿都会在同一个时间窗里改它。CI 的集成 job 跑到第 45 步时已经十几分钟，
早先留下的待支付订单正好被 `OrderTimeoutCloseJob` 关掉并回补，5 件库存加回来，和本次的 5 次扣减叠加，
"少扣"看起来像"多还"。本地是短跑，没有十几分钟前的单，所以一直是绿的。

**修法**（`scripts/verify-mq-down.py`）：从"看总数"改成"看这几单自己的流水"——
查 `t_inventory_log` 里这 5 个订单号，要求**每单恰好 1 条 `DEDUCT`、没有 `ROLLBACK`**。
总库存仍然打印出来（带 `%+d`），但只作参考、不作断言。

**负向**：把流水查询改成恒返回空（模拟"库存没按单扣"），脚本立刻红：
`库存没按单扣减：缺流水 5 单`，退出码 1。

## 2026-12-14（第七十六轮）：订单事件事务性 outbox —— 发不出去不再丢，只是晚到

第七十五轮把发事件挪出请求线程，解决了"Kafka 慢会拖垮下单"，但代价是投递队列有界（256），
队列满就**丢事件**：商品销量少算，而且只能靠对账猜是哪几单。这轮换成"落单与事件同事务 + 中继补投"。

**改了什么**

- `deploy/sql/01-schema.sql`：新增 `t_order_event_outbox`（`uk_event_id` 唯一、
  `idx_due(status, next_retry_time, id)` 撑住"只捞到点的一批"）；
- 新增 `entity/OrderEventOutboxEntity`、`mapper/OrderEventOutboxMapper`、
  `service/OrderEventOutboxService`、`job/OrderEventRelayJob`、`metrics/OrderEventOutboxMetrics`、
  `dto/OrderEventOutboxItem`；
- `OrderPersistService.save()`：落单、明细、事件行写在**同一个事务**里；信封（`eventId`）在写库这一刻定稿，
  之后重试多少次都是同一个 ID，消费端幂等才有依据；
- `OrderService`：删掉 `eventPublisher` / `eventDispatcher` 两个依赖和 `publishOrderCreated()`；
- **删除** `support/OrderEventDispatcher.java` 及其 4 个单测；
- `DomainEventPublisher`：新增 `publishRaw(topic, bizKey, message, timeoutMillis)`，同步等 broker ack；
- `InternalOrderController`：新增 `GET /events/dead`、`POST /events/reopen`、`GET /events/summary`；
- `application.yml`：`yichen.order.outbox.{enabled, relay-initial-delay, relay-interval,
  metrics-initial-delay, metrics-interval}`；
- `deploy/prometheus/rules.yml`：新增 `YichenOrderEventOutboxDead`（`dead > 0` 持续 5 分钟）。

**为什么把异步投递器删掉**

它是"两条路"的一半：请求线程异步发 + 中继补投，同一事件会被发两次（消费端幂等扛得住，但没必要），
更要紧的是"队列满就丢"那条路还在——等于只解决了阻塞，没解决丢。只留中继之后，请求线程只写一行
outbox（几十微秒，连队列都不碰），投递失败一律靠表里的 `attempts` 重来。

**两个刻意的实现选择**

1. **状态推进全是条件更新**（`WHERE status='PENDING'`）。中继可能多实例跑，也可能一轮没跑完下一轮就起来；
   无条件 update 会把"已 SENT"覆盖成 DEAD，等于把发出去的事件再作废一次。`markSent` 返回 false
   代表"别人先改了"，这是重复投递的正常现象，不计失败。
2. **同步等 ack**（3 秒）。异步发没法判断该标 SENT 还是该记一次失败，标错哪个方向都是永久错：
   标 SENT 的不再投（丢），标 PENDING 的会重复投。退避 2/4/8/16/32 秒、封顶 5 分钟，5 次用尽转 DEAD。

**一个实测出来的边界：重试预算约 62 秒**

本地停 Kafka → `docker compose start kafka`，broker 起来加 producer 换元数据要 10 秒以上；
脚本跑完这一整段，`attempts` 常常已经到顶，事件转 DEAD。这不是缺陷，是预算边界：
**短抖动自动恢复，长故障进 DEAD 等人工 reopen**（`GET /events/dead` 能看到、`POST /events/reopen` 能救）。
所以验收脚本不钉"恢复后一定自动补投"，只钉"不许卡在 PENDING"，DEAD 那条路由重开兜住。

**验证**

`scripts/verify-order-outbox.py`（14 项）：A 下单后事件自己变 SENT ／ B `event_id` 唯一键真的拦得住重复插入 ／
C 停 Kafka 连下 3 单：下单仍是快路径（最慢 74ms）、3 条全留在表里 PENDING 且 attempts 在涨 ／
D 次数刷到上限 → 转 DEAD、清单与 summary 都能看到 ／ E 起 Kafka 后每条都出结果、不卡 PENDING ／
F 重开后 `attempts` 归零并最终 SENT、已 SENT 的不被拉回队列、topic offset 按条数增长 ／
G `pending` / `dead` / `sent_total` 三个指标可抓 ／ H 测试数据清干净。

**负向**：把 3 单里任意一条 outbox 行手工 `DELETE`（模拟第七十五轮"发不出去就丢"的行为），
C 的「事件一条不丢」立刻红，退出码 1——断言不是空的。

单测 71 → **81**（order 模块）：`OrderEventRelayJobTest` 7、`OrderEventOutboxServiceTest` 6、
`OrderPersistServiceTest` 同事务 +1、删除 `OrderEventDispatcherTest` 4。全仓合计 **268**
（README 里原先写的 256 与实测差 12，本轮一并改正）。回归也跑了：
`verify-mq-down.py`（p50 91ms、库存 57→52、恢复后 offset 增长）、`verify-sales.py` 全通过。

## 2026-12-14（第七十五轮补二）：Nacos 删配置不触发刷新，恢复时被"删"成了 503

第七十五轮的 CI（run 49263885832）第 48 步新加的 `verify-order-budget.py` 红，
annotation 只有两条：

```
- G 恢复后耗时正常 — F 未通过，跳过
- F 配置恢复后下单正常 — status=503 下单响应已超出预算…在「查询商品 1002」前中止
```

意思是 A~E 全过（预算确实生效、确实不落单不扣库存），**恢复配置之后下单还是 503**。

**根因**：脚本原来在"开始时 Nacos 里没有这份 dataId"的情况下，恢复用的是 `DELETE`。
CI 上第 47 步 `verify-config-refresh.py` 跑完正好把 dataId 删掉了，所以第 48 步开始时
`original is None` → 走 DELETE → **客户端没有因为"配置被删除"而刷新**，`Environment` 里
还是上一次推送的 `1ms`，于是恢复之后每一单都 503。

本地一直绿，是因为本地 Nacos 里那份配置**存在**（`timeout-minutes: 15` 那种历史残留），
恢复走的是"重新发布"，客户端收到变更、刷新、回到 10s。**"本地绿、CI 红"again：差别在初始状态，
不在被测逻辑。**

**修法**（`scripts/verify-order-budget.py`）：

- 恢复一律走 `publish_nacos_config()`，`original is None` 时发布一份**不含 `create-budget`** 的最小内容，
  不再 DELETE。要的是"有变更事件"，不是"配置不存在"。
- F 的轮询从 10 次 × 1 秒放宽到 20 次 × 1.5 秒（配置推送有延迟，别拿 1 秒当契约）。
- F 失败时把当前 Nacos 内容打进 annotation，下次一眼能看出是"没恢复"还是"恢复得慢"。

**验证**：本地先 `DELETE` 掉 Nacos 那份 dataId（精确复现 CI 的初始状态）再跑 → `7/7` 通过，
F 156ms。之前在这个状态下跑一定会在 F 红。


## 2026-12-14（第七十五轮补）：异步化改了日志文案，第 45 步的"反向证据"失配

第七十五轮的 CI（run 49259755781）第 45 步 `verify-mq-down.py` 红，annotation 是
「日志里没有「事件发送失败」，可能 Kafka 没停成，或者异常被吞了」。

这条断言本身是对的、也是必要的——它是那一步的**反向证据**：没有它，脚本可能只是"Kafka 停了个寂寞"，
下单照样 200，用例空转还全绿。问题在于它钉的是一个**具体的日志句子**。

异步化之后 `send()` 的阻塞异常不再从 `OrderService` 抛出（那里原来打「订单创建事件发送失败」），
而是被投递线程接住，打的是「下单事件投递失败（不影响已落库的订单）」。
两句话说的都是同一件事，脚本只认第一句，于是红。

**修法**（`scripts/verify-mq-down.py`）：反向证据改成认语义，同时匹配
`事件发送失败` 和 `下单事件投递失败` 两种文案，并打印命中次数；失败文案也把两种都列出来。

**验证**：本地复跑 `PASS`。停服期间 p50 **74ms**（修复前是 582ms，因为那时每单都真的在
`max.block.ms: 500` 上等），日志命中"发送失败记录 3 次"，库存 57 → 52 按 5 单准确扣减，
恢复后 offset 1869 → 1870 事件补写成功。

## 2026-12-14（第七十五轮）：用户看到 504、单却成了——把"消息发不出去"和"用户能不能下单"拆开

上一轮做负向时暴露的：把 Kafka 的 `max.block.ms` 从 500 调到 60000，5 单全部 **15 秒返回 504**，
而 order 在后台把 5 单都做完了、库存也扣了。用户看到失败，系统认为成功——他重试就是重复下单，
不重试就是钱货两空。这是真正需要改代码的语义问题，不是脚本问题。

**根因有两层，之前混在一起**：

1. **`KafkaTemplate.send()` 会阻塞调用线程**。它拿不到 broker 元数据时就按 `max.block.ms` 等，
   而这个值原本是"别丢消息"的旋钮——调大它就等于把 Kafka 的可用性接进了下单的响应时间。
   代码注释写着"消息发送失败不影响下单主流程"，但**吞得掉异常、吞不掉阻塞**。
2. **下单链路没有总预算**。查商品 → 扣库存 → 落单 → 建支付单 → 发事件，每段都有自己的超时，
   加起来没有上限；网关的 15 秒是唯一的兜底，而它兜底的方式就是 504 —— 恰好是最坏的结果。

**修法一：下单事件改成异步投递**（`support/OrderEventDispatcher.java`，新增）

- 2 线程 + 有界队列 256 + `AbortPolicy`。请求线程只做一次入队。
- 刻意不用 `CallerRunsPolicy`：队列满时把任务扔回调用线程，绕一圈又回到"发消息决定下单快慢"。
- 队列满 → 丢事件 + `yichen_order_event_rejected_total`；任务内部异常 → `yichen_order_event_failed_total`。
  丢一条事件最坏是商品销量少算，有对账兜底；丢一笔订单是资损，两者不能同等对待。
- 关停等 5 秒，等不到打 warn 说明丢了几条。
- `OrderService.publishOrderCreated` 从直接 `eventPublisher.publish(...)` 改成 `dispatcher.dispatch(...)`。

**修法二：给下单加响应预算**（`support/OrderCreateBudget.java`，新增）

- `yichen.order.create-budget` 默认 `10s`，小于网关 15 秒，留 5 秒给序列化、网络和网关自己。
- 进 `create()` 记 deadline（从幂等锁之后起算，等锁的时间不算），在**查商品 / 扣库存 / 建支付单**
  之前各查一次剩余量；不够就抛 `503`，文案写明是在哪一步前中止的。
- **中止点必须落在还能收手的地方**：扣库存前中止什么都不用做；扣库存后中止走既有的
  `catch` 回滚库存。否则就是"单没下成、货被锁住"，和原来那个问题一个性质。
- 配置每次从 `Environment` 现读（不注入 final 字段），Nacos 改完立即生效——这是第七十四轮补
  热刷新踩过的坑，不想再踩一次。
- 指标 `yichen_order_create_budget_exhausted_total`。

**验证**（`scripts/verify-order-budget.py`，新增 7 项）

- 正向 `7/7` 两次：A 基线 102ms；B 把 Nacos 的预算改 `1ms` 后第 2 次下单就 `503 + 文案含「预算」`；
  C 订单数只 +1（就是那笔成功后被取消的），**被中止的请求一条单都没落**；D 库存 441 → 441；
  E 指标 0 → 1；F/G 配置恢复后 151ms、200。
- 负向：`inject_budget(..., "10s")`（等于不收紧）→ `6/7`，B 红
  （"20 次下单全部成功，预算没有生效"）+ `::error::`。
- **关键实验**：`max.block.ms` 改回 60000 重建 order、停掉 Kafka，连下 5 单 —— 全部 `200`，
  第 1 单 2025ms（冷启动），其余 **81~93ms**。同样配置在修复前是每单 15016ms + 网关 504。
  实验后已恢复 500 并重建。

**单测**：order 62 → 71（`OrderCreateBudgetTest` 5、`OrderEventDispatcherTest` 4），总 247 → 256。
`OrderService` 构造器新增两个参数，4 个既有测试同步补 mock。

## 2026-12-14（第七十四轮补二）：`compose stop` 回来不等于 Redis 已经停——降级脚本补"等停干净"

第七十四轮补的 CI（run 49247138154）第 45 步转 success，接着第 48 步
`verify-redis-down.py` 红了，第 49 步起 skipped。本地复跑 **6/6 通过**，不复现。

**这个脚本的六项全是"Redis 停着"或"Redis 刚起"时的断言**，所以停/起两个动作到底有没有
完成，直接决定断言成不成立。原来的写法是 `set_redis("stop")` 之后立刻往下走：

```python
set_redis("stop")
# 然后马上断言"库存查询降级查库"
```

`docker compose stop` 返回只代表**信号发出去了**，不代表进程退了、端口关了、连接池里的老连接
已经坏了。上一轮 `verify-stock-release-quantity.py` 已经在同一个坑上红过一次（那里是 Feign 在
`stop` 之后三秒还打得通），这次是同一种病换个脚本犯。

更糟的是**这一项的失败长得像另一项的失败**：Redis 其实还活着，查询继续走缓存返回 200、
值与数据库一致 → B/C 通过；下单也正常返回 200 → D 判死（期望 503）。日志里看到的是
"下单 fail-closed 红"，人就会去查幂等逻辑，方向从一开始就是错的。

**修法**（`scripts/verify-redis-down.py`）：

- 新增 `wait_redis_down(timeout=60)`，双条件轮询：`docker inspect` 的 `State.Status` **不是** `running`，
  且 `redis-cli PING` 不通（容器没了 `exec` 进不去也算不通）。两个都满足才继续，60 秒等不到就
  判一条前置项 `Redis 停干净` 红，并**先把 Redis 拉回来**再退出——脚本自己弄坏的环境要自己收拾。
- 恢复段的窗口放宽：E `25 → 45` 秒、F `20 → 40` 秒。CI 上连接池重建比本地慢，本地 0.4/0.1 秒
  不代表那边也这么快。
- `bad()` 补 `::error::`（同前几轮）。这个脚本之前一条 annotation 都不产生，CI 上只能看到
  "Process completed with exit code 1"，等于盲猜。

**验证**：

- 正向连续两次 `6/6`。B/C 各等 8.1 秒（连接池暴露坏连接的时间，本地稳定），D `503 缓存不可用…`，
  E 0.4/0.5 秒 TTL=300，F 0.1 秒下单成功。新增的等待行会打印 `redis 容器=exited，PING 已不通`。
- 负向：`wait_redis_down` 第一行改成 `return False`（模拟"等不到停干净"）→ `1/2 通过`，
  `[FAIL] Redis 停干净 — 60 秒内没停干净，后面的降级断言不成立`，紧跟一行 `::error::`，
  且脚本把 Redis 拉回 `PONG` 之后才退，不是中途死掉。

## 2026-12-14（第七十四轮补）：MQ 故障注入在第 45 步红了——断言把"第一单冷启动"当成了"发消息阻塞"

第七十四轮的 CI 在第 45 步 `verify-mq-down.py` 红了（第 1~44 步全绿，包括本轮新加的门闩时长断言）。
本地没起网关，第一次复现直接卡在登录，起了 auth/gateway/user/product 之后才跑通。

**复现到的现象**：5 单里 1 单 3.6 秒，其余 0.57 秒左右，`p50=582ms`。
脚本原来的断言是"任何一单超过 1.5 秒就红"——于是这一单把整步判死。

**两件事被混在一起了**：

1. **0.57 秒是正常的**。`max.block.ms: 500` 在 Kafka 不可达时对每单生效，5 单稳定 567~578ms。
   这是设计取舍（"停服期间单笔最坏等待约 0.6 秒"写在配置注释里），不是退化。
   脚本原来的注释说"耗时不该劣化"，跟实测不符。
2. **3.6 秒是第一单冷启动**。停服后第一单要建连接、Feign/Nacos 缓存都还冷，
   CI 上更慢。拿它做性能判定等于在测环境。

**修法**（`scripts/verify-mq-down.py`）：

- 停服后先下一单**预热**，不计入统计；库存基线也挪到预热之后读（预热单同样扣了库存，
  否则"库存不对：52 - 5 应为 47 实际 46"——我第一次改完就踩了这个）。
- 判定改成 **p50 > 1000ms** 或 **≥2 单超 1.5 秒** 才算红，并打印全部单笔耗时。
  真踩到 `max.block.ms` 时是每单都慢，p50 一定看得出来；单笔抖动不该判死。
- `failures` 统一补 `::error::`（同前几轮），CI 上至少能看到是哪条断言。

**负向**：把 `max.block.ms` 从 500 改成 60000 重建 order → 每单 **15016ms**、网关 504、
p50 15016ms > 1000 红，`::error::` 三行分别是"5 次下单失败""p50 超 1000ms""库存不对"。
这同时暴露一个既有问题（不在本轮修）：**网关 504 之后 order 仍在后台把单做完**，
用户看到失败、库存却扣了——5 单 504，库存仍然少了 5。属于"超时语义"问题，值得单独一轮。

**验证**：恢复 `max.block.ms: 500` 重建后连续两次 `PASS`，单笔 567~578ms 稳定。

## 2026-12-14（第七十四轮）：0/1 只知道"停了"，不知道"停了多久"

第七十三轮让 `paused` 能被看见，但它只有 0 和 1。告警里 `paused > 0 for 10m` 说的是"已经停了十分钟以上"，
看板上也只有一个"暂停中"的红点——出了事故复盘要写"那次忘了恢复，停了多久"，翻不出来。

这轮把时长补上：

- `QueryJobGate`：`pauseStartedAt`（本次起点）、`pausedSeconds()`（暂停中实时算，未暂停 0）、
  `lastPauseSeconds()`（最近一次完整暂停的时长）、`pauseCount()`（累计次数）。
- **重复 pause 不重置起点**：`pause()` 里先 `paused.getAndSet(true)`，只有从"没暂停"翻到"暂停"时才记起点、
  才把次数 +1。脚本重跑、运维手滑点两下，都不该把"已经停了 47 分钟"清零——那正是最该留住的数字。
- 新指标：`yichen_payment_query_job_pause_seconds`（实时秒数）、`_last_pause_seconds`（上次时长）、
  `_pause_count`（累计次数）。依旧是 Gauge 直读内存，不刷新、不查库。
- 新规则 `YichenQueryJobPausedLong`：`yichen_payment_query_job_pause_seconds > 3600`，`for: 1m`，`severity: critical`。
  和原来的 `YichenQueryJobPaused`（`paused > 0 for 10m`，warning）形成两层：10 分钟大概是"正在跑验证"，
  1 小时则大概率是忘了或者人已经走了。描述里带 `{{ $value }}`，告警文本直接是"已暂停 3700 秒"。

**验证**（`scripts/verify-query-job-gate-metrics.py` 从 7 项扩到 10 项）：

- H：暂停 12 秒后 `pause_seconds=12.0`、`pause_count=2.0`；
- I：resume 后 `pause_seconds=0`、`last_pause_seconds=12.0`（当前值归零，历史留下）；
- J：`YichenQueryJobPausedLong` health=ok。
- 实测 `10/10`。
- 负向两处：`pausedSeconds()` 改成恒 `0` 重建 → `9/10`，H 红（`pause_seconds=0.0`）；
  `for: 1m` 改 `10m` → promtool 在 `eval_time: 8m` 处 `FAILED`（该报没报）。

**顺手记一个本地环境的坑**：负向验证用 `sed -i ''` 改过 `rules.yml`，`sed -i` 是"写临时文件再 rename"，
宿主机 inode 变了，而 compose 是**单文件 bind mount**，容器里挂载点变成 dangling——`docker exec cat` 报
No such file，Prometheus reload 报 `loading groups failed`，但 `docker exec ls` 还列得出文件名。
表现出来的现象是"SIGHUP 之后规则没更新"，很容易误判成 YAML 写错。修法是重建 prometheus 容器，
或者改文件时用 `python open(...,'w')` / `cp` 这种就地写（不动 inode）。已记进 `docs/TESTING.md`。

## 2026-12-14（第七十三轮补）：库存回补脚本在 CI 上红了——`compose stop` 返回不等于进程已退出

第七十三轮的 CI 在第 35 步 `verify-stock-release-quantity.py` 红了，第 36 步起全部 skipped。
这一步本轮没动过，上一轮 CI 是 success，本地 8/8 一直绿。

**定位**：该步的 F 段要证明"库存服务挂了，回补必须真失败"。原来的写法是

```
compose("stop", "inventory-service")
time.sleep(3)              # 注释写着"等 Nacos 摘除"
retry_once()               # 断言 released=0
```

`docker compose stop` 返回只代表**停的信号发出去了**，进程可能还在收尾、连接还能被 accept，
Nacos 也没摘除。三秒的 sleep 在本地够（机器快、容器少），CI 上容器多、CPU 紧张，
三秒后 order 侧那一发 Feign 仍然打得通，于是 `released=1`，F 直接红。

**修法**（`scripts/verify-stock-release-quantity.py`）：

- 新增 `wait_container_down(service, seconds=90)`：轮询 `docker inspect` 的 `State.Status`，
  同时用 `GET {INVENTORY}/actuator/health` 探活，**两个条件都满足**（容器非 running 且端口不可达）
  才认为真停了；90 秒还不满足就判红并说明是"停不干净"，不去做后面那条注定不稳的断言。
- 顺序调整：**先停干净，再造向下单**。原来是"先造数再停服务"，中间那段窗口里单已经存在、
  服务却还活着，一旦 retry 撞进去就把单标记成已回补，后面再也没法验。
- C 段的 `scanned == 1` 放宽成 `>= 1`：库里如果有别人留下的待回补单，scanned 更大是正常的，
  这条断言要管的是"目标订单被补上"，不是"全世界只有这一笔"。
- `bad()` 现在额外打印 `::error::`（同公平性脚本）——CI 的日志匿名拉不到，
  只有 annotation 能读到失败细节。这次红的时候拿到的就只有一句 "exit code 1"，什么都没说。
- `wait_healthy` 超时提示从"180 秒"改成"240 秒"（实际就是 240，文案写错了）。

**验证**：

- 正向：`8/8 通过`。F 段日志变成 `容器状态=exited，探活已失败` 才开始断言——
  这一行就是"真的等到了"的证据。
- 负向：把 `probe_inventory()` 改成恒 `return True`（假装永远连得上）→ `6/7`，
  红的是新加的 `F 库存服务停干净`，并且 `::error::` 行也正常输出。
  说明这个等待不是装饰：停不干净时脚本会明说，而不是拿一条假断言去撞运气。
- 回归：恢复后重跑 `8/8`，inventory 容器回到 healthy。

## 2026-12-14（第七十三轮）：暂停之后忘了恢复，没人知道主动查单停了

第七十二轮把"暂停定时查单"做成了一条手工命令（验证脚本独占游标、排查时临时停手）。少了一半：
**暂停了没人知道，忘了恢复也没人知道**。主动查单停摆不像报错那么显眼——不抛异常、不打 ERROR，
只是不再有人把"渠道回调丢了"的单补回来，订单一直停在 `PENDING_PAYMENT`，直到超时关单。

这轮把门闩状态变成指标 + 一条告警：

- payment：`yichen_payment_query_job_paused`（0/1）与 `yichen_payment_query_job_skipped_rounds`
  （累计被挡掉的轮次）。都在 `metrics/QueryJobGateMetrics.java`。
- 和上一轮积压指标的区别：**这两个值本来就在内存里**，Gauge 直接读 `QueryJobGate` 的原子变量，
  不需要 `@Scheduled` 刷新，也不碰数据库。上一轮要定时刷新是因为得 COUNT 表。
- 规则（`rules.yml` 新增 `yichen-query-job-gate` 组）：`YichenQueryJobPaused`，
  `max by (application) (yichen_payment_query_job_paused) > 0`，`for: 10m`。
  10 分钟的依据：一次验证脚本暂停几十秒到两三分钟，10 分钟足够区分"正在跑验证"和"忘了"。
- `rules_test.yml` 第 10 组：1 持续 9 分钟不触发、12 分钟触发（`for` 真的在等）。

`skipped_rounds` 没配告警：它只在暂停期间涨，属于排查用的旁证（"暂停生效了没有"），
配规则会和 `paused` 重复报一次。

**验证**（`scripts/verify-query-job-gate-metrics.py`，7 项）：

- A 开跑前没被别人暂停着 → B pause 后 actuator `paused=1`、`skipped_rounds` 可读
  → C Prometheus 通过抓取拿到 1 → D 规则 `health=ok` → E **此刻不告警**（`for: 10m` 在等，
  只认 `state=firing`，`/api/v1/alerts` 里的 pending 不算）→ F resume 后 actuator 与 Prometheus 都回到 0
  → G 收尾时门闩是恢复状态（别把服务留在暂停里）。
- 实测 `7/7`。
- 负向两处：
  - Gauge 改成恒 0（`g -> 0d`）重建 → `5/7`，B、C 红（指标不再反映暂停）；
  - 规则 `for: 10m` 改 `1s` → promtool 在 `eval_time: 9m` 处报 `FAILED`（该不报的时候报了）。
- 回归：`mvn verify` 244 个单测全绿（payment 100 → 102）。

## 2026-12-14（第七十二轮）：查单脚本在 CI 上随机红——不是脚本的错，是定时任务在抢游标

第七十一轮的 CI 红了：第 39 步"主动查单的公平性（`scripts/verify-query-fairness.py`）"失败，
第 40 步起全部 skipped。这一步本轮没动过，前一版 CI 是绿的，本地也一直绿——典型的偶发。

**定位**：`verify-query-fairness.py` 要证明"预算掐断时，被跳过的是最新的单，最老的 20 笔一定会轮到"，
它靠的是 Redis 里那个跨轮共享的游标 `yichen:payment:query:cursor`，连跑三轮手工轮次。
而 payment 里还有一个 60 秒一轮的 `PaymentQueryJob`，用的是**同一个**游标。它插进来的那一轮同样
按正序推进游标，于是会出现：脚本清完游标造好数，定时任务先跑了一轮，把它推到 n=20，
脚本的三轮从 21 开头——"最老的 20 笔必须被查到"直接红。

脚本里已经加过两轮补丁（开跑前清游标、把"重叠几笔"改成"是否推进"），都只是降低概率：
清游标的时机和定时任务的相位无关，本地连跑两次就复现出"相邻重复 9 笔"（正常是 0 笔）。

**修法**：给定时查单加一个门闩 `QueryJobGate`，让脚本能确定性地独占游标。

- `job/QueryJobGate.java`（新增）：`paused` + `running` 两个 `AtomicBoolean` + `skippedRounds` 计数。
  `tryEnter()` 用 CAS 拿"一轮在跑"的位，拿不到就跳过这一轮（**不排队**——排队会让 fixedDelay 越积越多）；
  拿到之后再看一次 `paused`，与 `pause()` 交错时以暂停为准，宁可少跑一轮也不要在暂停期间偷偷推游标。
  `pause()` 置位后**等正在跑的那一轮走完**（上限 40 秒，一轮被预算掐断在 20 秒内），放它跑完的话它还会推一次游标。
- `job/PaymentQueryJob.java`：`queryWaitingPayments()` 首行进 `gate.tryEnter()`，末尾 `finally gate.leave()`；
  跳过时打一行信息日志带累计跳过数。手工接口 `/query/run` 走的是 runner，不经过门闩，运维仍然能随时手工跑。
- `controller/InternalPaymentController.java`：新增 `POST /internal/payments/query/job/pause`、
  `POST /internal/payments/query/job/resume`、`GET /internal/payments/query/job`，返回
  `dto/QueryJobState(paused, running, skippedRounds)`。
- `scripts/verify-query-fairness.py`：从 4 项扩到 7 项。开跑先 pause（断言 `paused=true running=false`），
  跑完在 `finally` 里 resume（resume 失败会打印补救命令，不静默）；新增 F 项**等定时任务真的撞上门闩**
  （`skippedRounds` 增长 ≥ 1，最多等 150 秒）——只断言接口返回 200 是测不到门闩的；
  清理也算一项。失败时额外打印 `::error::` 行，CI 的日志匿名拉不到，annotation 是唯一能读到的失败细节。
- `.github/workflows/build.yml`：该步骤加 `timeout-minutes: 6`（F 项最坏要等两分钟）。

**验证**：
- 正向：`7 通过 / 0 失败`，相邻重复 **0 笔**（改之前本地两次分别是 9 笔和 0 笔）。
  门闩一次就拦到：`F 暂停期间定时轮次被门闩挡住 — 等了 0s，被挡 1 轮`。
- 负向：把 `queryWaitingPayments()` 的门闩判断改成 `if (gate.isPaused() && false)`（永远放行）重建后重跑 →
  `6 通过 / 1 失败`，红的是 F（等了 150 秒被挡 0 轮）；同一轮里 E 的相邻重复从 0 涨到 **10 笔**，
  正是 CI 上那种插队形态。
- 回归：`verify-query-budget.py` 仍 `6 通过 / 0 失败`；`mvn verify` 242 个单测全绿（payment 94 → 100）。

## 2026-12-14（第七十一轮）：积压从"能查"变成"会喊人"

前六轮把库存回补和退款两条线做成了：可列清单、可重开、不假装成功。但它们的共同前提是**有人主动去查**。
日志会被后面几万行刷走，清单接口不拉就永远没人知道，毒单可以静静地躺几天。

这轮把两个积压数变成 Prometheus 指标：

- order：`yichen_order_stock_release_pending`（还能自动重试的）与 `yichen_order_stock_release_stuck`
  （重试到顶、只能人工的）。分开两个指标是因为只看总数分不清"系统还在自愈"和"已经有单卡死了"。
- payment：`yichen_payment_refund_unsettled`（UNKNOWN + FAILED），复用第六十六轮的 `countUnsettled()`。

实现上用 `@Scheduled` 每 30 秒把查询结果写进 `AtomicInteger`，Gauge 只读内存。**不**在 Gauge 的
取数函数里直接查库：Gauge 每次 scrape 都会求值，等于把数据库查询挂到监控抓取路径上，抓取越密越慢。
刷新失败时保留上一次的值并 warn——清成 0 会让看板显示"全部处理完了"，比不刷新更糟。

规则（`deploy/prometheus/rules.yml` 新增 `yichen-business-backlog` 组）：

- `YichenStockReleaseStuck`：`max by (application) (yichen_order_stock_release_stuck) > 0`，`for: 5m`；
- `YichenRefundUnsettled`：`max by (application) (yichen_payment_refund_unsettled) > 0`，`for: 30m`。

阈值差异来自业务语义：毒单意味着库存已经少还、可能超卖，出现就该看；悬单短暂存在是正常的
（渠道超时后等自动重试），持续半小时才是问题。

单测 +4（总 234 → 238）：两个指标类各两个用例，重点是"刷新抛异常后值不变"。

新脚本 `scripts/verify-backlog-metrics.py`（8 项，进 CI 第 37 步）验证的不是"代码里注册了 Gauge"，
而是整条链路：造 3 笔毒单 → actuator 上的指标变成 3 → pending 仍是 0（毒单不算可重试）→
Prometheus 抓到同一个值 → 两条规则 health=ok → 退款悬单两边数值一致 → 清理后指标回落 → 数据清干净。

负向验证两处：
- 把 Gauge 名字改成 `..._stuck_v2`，B/D/G 三项红（5/8）——指标断链、Prometheus 查不到、清理后也无法回落；
- 把规则 `for: 5m` 改成 `for: 1s`，`promtool test rules` 立刻失败（3m 时就触发了，但用例期望为空）。

## 2026-12-14（第七十轮）：明细缺失不能算"已回补"

第六十九轮把两处"假装成功"堵掉了，还剩第三处：`OrderStockReleaseService.release` 碰到订单明细为空，
只打一条 error 就把 `stock_released` 置 1，注释写的是"回补无从下手，标记已处理避免无限重试"。

问题不在"避免无限重试"这个动机，而在"标记已处理"这个动作：这笔单从此既不在待回补清单里
（`stock_released=0` 才是候选条件），也不会进毒单清单（`attempts` 一直是 0），
库存少还了却没有任何地方能看到。**无从下手不等于处理完成。**

改动只有一处：明细为空时改成 `increaseReleaseAttempts(orderNo)` 并返回 false，
让它按正常重试节奏累积到 `MAX_RELEASE_ATTEMPTS=5`，然后进毒单清单等人工。
定时任务的 `failed` 计数也会把它算进去，日志里能一眼看到"扫描 1、失败 1"。

不改成"抛异常"的原因：明细缺失是稳定状态，不是瞬时故障。抛异常会让这一轮循环提前中断；
记失败次数则和别的回补失败走同一条路，语义统一。

单测 `OrderStockReleaseServiceTest` 第三个用例从 `should_mark_released_when_items_missing` 改成
`should_count_attempt_when_items_missing`：断言返回 false、`increaseReleaseAttempts` 被调用、
`markStockReleased` 从未被调用。数量不变（总 234）。

新脚本 `scripts/verify-stock-release-missing-items.py`（6 项，进 CI 第 36 步）：

- A 造单 `OD-MI-1`（CANCELLED / released=0 / attempts=0），故意不造 `t_order_item`；
- B 跑一轮回补：`failed=1`、`stock_released` 仍是 0、`attempts=1`；
- C 再跑 4 轮：`attempts=5`，仍在待回补状态；
- D 出现在 `GET /internal/orders/stock-release/stuck?maxAttempts=5`；
- E reopen 后 `attempts=0`，再跑一轮仍失败（`attempts=1`、`released=0`）——重开不能把"缺明细"变成"已回补"；
- F 清理。

负向验证：把这段改回 `markStockReleased + return true`，B/C/D/E 全红（2/6）：
订单直接变成 `stock_released=1`，清单里找不到它，reopen 也被 409 拒掉。

## 2026-12-13（第六十九轮）：库存回补不许"假装成功"

第六十五到六十八轮一直在补"毒单能不能被看见、能不能被重开"，但回补本身有两处会**静默成功**，
比毒单更隐蔽——毒单至少还有 `release_attempts` 计数，这两处连痕迹都没有。

第一处：`InventoryService.rollback` 按**调用方传来的数量**加库存。订单明细和当时的扣减流水对不上时
（明细被改过、早期数据按别的数量扣的），就会凭空多还几件。多还的库存直接被卖掉，等于超卖。

第二处：`InventoryClientFallbackFactory` 对 `rollback` 返回 `Result.ok()`，注释还写着"回滚失败只记录
日志，由补偿任务兜底"。但返回 ok 让调用方看到的是成功，`OrderStockReleaseService` 立刻
`markStockReleased` 把 `stock_released` 置 1，补偿任务再也捞不到这笔单——库存永久少还。

改动（三个模块）：

- `InventoryService.rollback` 改为返回 `InventoryRollbackResponse`：数量以 DEDUCT 流水为准，
  与明细不一致的记 `adjusted` 并 warn；没有流水的商品记 `skipped`——没扣过就不该还，
  但必须让调用方看见"跳过了"，否则外部只看到一个 200，区分不了"全补了"和"全跳过"。
  `hasDeductFlow`（count 查询）换成 `findDeductFlow`（查实体），因为要用流水里的真实数量。
- `InternalInventoryController.rollback` 返回 `Result<InventoryRollbackResponse>`，
  `InventoryClient.rollback` 契约同步改成 `Result<InventoryRollbackResponse>`。
- `InventoryClientFallbackFactory.rollback` 不再返回 ok，改为抛
  `SERVICE_UNAVAILABLE`（"库存服务暂不可用，库存回补待重试"）。调用方已有的 try/catch 会把失败
  记成 `release_attempts + 1`，重试到顶后进毒单清单等人工——这才是一条完整链路。
- `OrderStockReleaseService.release` 拿返回值，`skipped > 0 || adjusted > 0` 时打 warn 并带上商品 ID。

单测：inventory 12 → 13（改 2 个已有用例适配 `selectOne`，新增"按流水数量回补而不是按请求数量"，
断言 `increaseAvailable(1001, 2)` 而不是 `(1001, 5)`）；order 的 `OrderStockReleaseServiceTest` 三处
mock 适配新返回类型。总 233 → 234。

新脚本 `scripts/verify-stock-release-quantity.py`（8 项，进 CI 第 35 步）用三条独立商品走一遍：
明细 1111×5 / 1112×3，只给 1111 造 2 件的 DEDUCT 流水 → 回补后 1111 从 100 变 102（不是 105）、
1112 保持 50（无流水不凭空加）→ 停掉库存服务造第二单 → 回补 `failed=1`、`stock_released` 仍是 0、
`attempts=1` → 恢复后再跑补成功 → 清理。

负向验证：把"按流水数量"改回"按请求数量"、把降级改回 `Result.ok(null)`，D 和 F 同时红（6/8）：
1111 变成 105，库存服务停着却被标记 `stock_released=1`。两处必须一起删——单独删一处只会红一项。

## 2026-12-13（第六十八轮）：库存回补毒单只能看，不能清

第六十五轮给库存回补开了"人工出口"：`GET /internal/orders/stock-release/stuck` 列清单、
`POST /internal/orders/stock-release/retry` 手动重试。但 `retryStockRelease(maxAttempts, limit)`
的查询条件是 `release_attempts < maxAttempts`——**恰好把清单里那些 `attempts >= 5` 的毒单排除了**。
也就是说这个"出口"对毒单无效：列得出来、点得动，但那一轮扫不到它，`attempts` 永远是 5。
和第六十六/六十七轮退款侧一样，是"能看不能救"，只是方向相反（退款是能看到但打不回去，
库存是能列出来但清不动）。

改动（三个文件，逻辑很薄，关键是条件）：

- `OrderPersistService.reopenStockRelease(orderNo)`：条件更新
  `SET release_attempts=0 WHERE order_no=? AND status='CANCELLED' AND stock_released=0`，
  返回 `update > 0`。`stock_released=0` 必须写在条件里——已经补过的单如果被重开，下一轮定时任务会
  再补一次库存，等于凭空多出货。
- `OrderService.reopenStockRelease(orderNo)`：先 `requireByOrderNo` 查出来，`CANCELLED` 之外的状态
  抛 `ORDER_STATUS_INVALID`；`stockReleased == 1` 抛"该订单库存已回补，不需要重开"；持久层返回 false
  （并发下被别人改掉）也抛错而不是假装成功。**两道防线**：接口层给可读错误，持久层兜住并发。
- `InternalOrderController`：`POST /internal/orders/stock-release/{orderNo}/reopen`，返回
  `Result<Boolean>`。

为什么重开只归零 `attempts`、不动 `stock_released`：毒单的 `stock_released` 本来就是 0，
真正的语义是"把重试次数复位，让它重新进入定时任务的扫描范围"。下一轮定时任务自然把它补上，
不需要在 reopen 里直接补库存——那样会把"重试"和"补库存"揉在一起，出错更难定位。

单测 +4（order 54 → 58，总 229 → 233，`OrderServiceStockReleaseTest`）：正常重开；已回补拒绝且
不碰持久层；非 CANCELLED 拒绝；条件更新返回 0（并发）时抛错。

新脚本 `scripts/verify-stock-release-reopen.py`（8 项，进 CI 第 34 步）走完整闭环：
造毒单 → 出现在清单 → 手动 retry 清不动（`scanned=0 / stuck=1 / attempts` 仍是 5）→ reopen 后
`attempts=0` 且状态不变 → 再 retry 补成功（`released=1`）→ 从清单消失 → 已回补的单 reopen 409 → 清理。

负向验证：把持久层的 `.eq(stockReleased, 0)` 和 service 层的"已回补拒绝"**两道一起删**，
G 项变红（7/8，`reopen(已回补)` 返回 200、库里的单被打回可重试）。只删一道另一道会兜住。

## 2026-12-13（第六十七轮）：FAILED 退款单只能看，不能救

第六十六轮把悬单列出来了，但列出来之后没地方下手：`execute`（`mock-refund` 走的也是它）
第 132 行碰到 `FAILED` 直接抛"已转人工"，`findRetryable` 只捞 `REQUIRED/REFUNDING`。
所以人工去渠道后台确认"这单其实能退、上次只是被临时拒绝"之后，在系统里**没有任何办法让它再跑一次**，
只能改库。清单有了，闭环缺一半。

改动：

- `RefundPersistService.reopenFailed(refundNo)`：条件更新 `SET status='REQUIRED', attempts=0,
  fail_reason=NULL, executing_until=NULL WHERE refund_no=? AND status='FAILED'`。
  条件里必须带 `status='FAILED'`——两个运维同时点，或者重开的一瞬间状态被别处改掉，只有一方能成功，
  不会把已经退成功的单打回待退款。
- `RefundService.reopen(refundNo)`：先查状态，只有 `FAILED` 放行，其余抛 `REFUND_STATUS_INVALID`
  并回报当前状态。**两道防线**：接口层给可读的错误，持久层兜住并发。
- `InternalRefundController`：`POST /internal/refunds/{refundNo}/reopen`。

为什么只认 FAILED：`REFUNDED` 重开等于重复退款；`UNKNOWN` 必须先用 `resolve` 定性（钱可能已经退了）；
`REQUIRED/REFUNDING` 本来就会被自动重试捞，不需要重开。

单测 +3（payment 89 → 92，总 226 → 229）：重开后状态回 REQUIRED、attempts 归零；非 FAILED 拒绝
且不碰持久层；条件更新失败（并发）时抛错而不是假装成功——最后这条很重要，运维看到 200 就会以为
已经排进重试队列了。

新脚本 `scripts/verify-refund-reopen.py`（8 项，进 CI 第 33 步）走完整闭环：

- A 造一笔 `FAILED`（attempts=3）；
- B 它出现在第六十六轮那个悬单清单里；
- C 先证明它是死单——直接 `mock-refund` 被拒（409，"退款失败次数超限，已转人工"）；
- D `reopen` 后库里是 `REQUIRED / attempts=0 / fail_reason 为空`；
- E 再 `mock-refund` → `REFUNDED`（`MockRefundGateway` 默认成功）；
- F 从悬单清单消失；
- G 对已 `REFUNDED` 的单再 `reopen` → 409，状态不变；
- H 清理。

实测 8/8。负向验证：把两道状态校验**同时**删掉（持久层的 `AND status='FAILED'` 和接口层的 if），
重建 payment 服务后 G 项红（7/8）——`reopen(REFUNDED)` 返回 200，库里那笔被打回 `REQUIRED`，
正是"重复退款"的形状。只删一道测不出来，因为另一道会兜住，所以负向必须两条一起删。

## 2026-12-13（第六十六轮）：退款转人工，也只有一个数字

上一轮把库存回补毒单的出口补上了，顺着找同一类问题：**"转人工"之后人在哪看**。

退款侧有两处写着转人工：

- `RefundService.execute` 调渠道超时——不知道钱退没退，置 `UNKNOWN`，注释"已转人工对账"；
- 失败次数到 `MAX_ATTEMPTS=3`——置 `FAILED`，注释"退款失败次数超限，已转人工处理"。

而"人工"能看到的只有 `GET /internal/refunds/unknown/count` 一个数字。两个问题：

1. 只有数量，**没有清单**——知道"有 2 笔"，不知道是哪 2 笔，`by-order/{orderNo}` 得先有订单号；
2. `FAILED` **一笔都不统计**：`findRetryable` 只捞 `REQUIRED/REFUNDING`，`countUnknown()` 只数 UNKNOWN。

比库存那轮更严重的是：这里卡住的是钱，不是库存。

改动：

- `RefundPersistService` 加 `findUnsettled(limit)`（`status in ('UNKNOWN','FAILED')`，
  按 `update_time` 升序——卡最久的排最前）和 `countUnsettled()`。补上原本缺的 `STATUS_FAILED` 常量。
- `RefundRetryRunner.Summary` 加 `stuck` 字段，每轮结束（**包括没有可重试单的早返回**）都查一次悬单数，
  `> 0` 打 warn 并给出清单地址。没有可重试单时更该报——"本轮 0 笔"很容易被当成一切正常。
- `InternalRefundController` 加 `GET /internal/refunds/unsettled?limit=50`，返回
  `UnsettledRefundItem`（refundNo、orderNo、paymentNo、amount、status、attempts、failReason、updateTime）。
  比现有 `RefundInfoDTO` 多带 `failReason` 和 `updateTime`：人工要先判断"去渠道后台查，还是直接重试"。
- 新增 payment 服务内部 DTO，没动跨服务的 `RefundInfoDTO`——改 record 构造参数会牵动所有调用方，
  而清单只有运维接口用得到。

单测 +2（payment 87 → 89，总 224 → 226）：`RefundRetryRunnerTest` 里
"没有可重试单时也要报 stuck" 和 "正常跑完一轮带上 stuck"。

新脚本 `scripts/verify-refund-unsettled.py`（7 项，进 CI 第 32 步）：直写 `t_refund` 3 笔
（UNKNOWN 带 failReason、FAILED attempts=3、REFUNDED），断言清单只含前两种且带失败原因；
`retry/run` 在无可重试单时 `scanned=0` 但 `stuck >= 2`；`resolve` 把 UNKNOWN 落成 REFUNDED 后
从清单消失；最后验证 FAILED 确实不在 `unknown/count` 里（旧接口看不见它）。

F 项刻意写成相对断言（`unknown/count` 和 `stuck` 各减 1、且 `stuck > unknown`），
不写"等于 0"：本地库里历史遗留了 6 笔 UNKNOWN，绝对值断言会假红。

实测 7/7。负向验证：把 `findUnsettled` 的 `in(UNKNOWN, FAILED)` 改成只 `eq(UNKNOWN)`
（等于退回旧行为），B/C/E 三项红（3/7，清单里只剩 UNKNOWN、FAILED 消失）。恢复后回到 7/7。

顺带记一笔环境问题：负向验证时宿主机 Docker 虚拟盘写满（59G 用尽），MySQL 报
`The table '/tmp/#sql...' is full`，`DELETE` 直接 `Lock wait timeout`。`docker builder prune -f`
回收了 21.4G 构建缓存后恢复。这类"删表报锁等待、实际是磁盘满"的误导性报错值得记下来。

## 2026-12-13（第六十五轮）：库存回补重试到顶的单，只剩一句注释

前几轮一直在收后台任务的查询成本，这轮换了个角度看同一个任务——**失败之后怎么办**。

`OrderTimeoutCloseJob.retryStockRelease()` 每轮捞的是：

```sql
WHERE status = 'CANCELLED' AND stock_released = 0 AND release_attempts < 5
ORDER BY id ASC LIMIT 50
```

`release_attempts` 每次回补失败加一。第 5 次失败之后，这一单就永远不在候选集里了。
代码注释写着"超过阈值留给人工"，服务类的类注释也写着同样的话——但"人工"这两个字没有任何落地点：

- 没有接口能查出"到底是哪几单"；
- 每轮任务只打 `扫描= 成功=`，到顶的单不进入任何计数；
- 库存服务侧只会反复 warn "无扣减流水，跳过回滚"（如果明细丢了）或者干脆没日志。

结果就是库存永久性地少着，而且没人知道少在哪几单上。这比"重试慢一点"严重得多。

改动：

- `OrderPersistService.findStockReleaseStuck(maxAttempts, limit)`：`status='CANCELLED'` +
  `stock_released=0` + `release_attempts >= maxAttempts`，按 id 升序取前 N 条。
  和"待回补"那条查询共用 `idx_release_pending (status, stock_released, id)`——两个等值条件定位，
  只是第三列的比较方向相反，不需要新索引。
- `OrderTimeoutCloseJob` 抽出 `retryStockRelease(int maxAttempts, int limit)`，返回
  `record StockReleaseRetryResult(scanned, released, failed, stuck)`；失败现在单独计数
  （原来抛异常只是 log 一下，`扫描= 成功=` 两个数字对不上时看不出差在哪）。
  `@Scheduled` 那层变成薄封装：有积压打 info，`stuck > 0` 打一条 warn，并把查询地址写进日志。
- `InternalOrderController` 加两个接口：
  - `GET /internal/orders/stock-release/stuck?maxAttempts=&limit=`：毒单清单
    （订单号、attempts、金额、创建时间——只有订单号还得回库翻）；
  - `POST /internal/orders/stock-release/retry?maxAttempts=&limit=`：手动跑一轮回补。
    定时任务 60 秒一轮、批量 50，验证脚本等不起；参数化之后 2~3 单、attempts=1 立刻能看到效果。

单测 +3（order 51 → 54，总 221 → 224）：

- `OrderTimeoutCloseJobTest`：成功/失败分开计数（抛异常也算失败，不能让一单炸了把整批算成成功）；
  可重试的一单都没有但毒单还在时，`stuck` 仍要报出来。
- `OrderPersistServiceTest`：用 `ArgumentCaptor` 拿到 wrapper 的 SQL 片段，断言三个条件都在、
  且是 `>=` 不是 `>`（第 5 次失败后就已经到顶，不该等到第 6 次才暴露）。

新脚本 `scripts/verify-stock-release-stuck.py`（8 项，进 CI 第 31 步）：SQL 直造 4 单——2 条正常待回补
（attempts=1）、2 条毒单（attempts=5），明细都指向 product 1001（库存服务没有对应 DEDUCT 流水时
会 warn 跳过并返回成功，正好不用额外造库存流水，也让"被处理"可断言）。断言：清单只含毒单；
`maxAttempts=6` 时不出现（阈值是 `>=`）；手动重试后正常单 `stock_released=1`、毒单 attempts 仍是 5；
回补跑完毒单仍在清单里（出口是持久的）。

实测 8/8。负向验证：把 `ge` 改成 `gt` 重建 order 服务，B/D/G 三项红（5/8）——
清单空、`stuck=0`、跑完还是空，正是"毒单消失"的样子。恢复后回到 8/8。

另外确认了定时那条路径真的会告警：手工留一条 attempts=5 的单，等一轮（60 秒）后日志出现

```
WARN 库存回补有 1 单重试到顶（attempts >= 5），任务不再处理，需要人工介入；
     清单：GET /internal/orders/stock-release/stuck?maxAttempts=5
```

## 2026-12-13（第六十四轮）：我的订单列表，一页 25 单查 25 次明细

翻 `myOrders` 的代码，看到它给每一单调一次 `persistService.itemsOf(orderNo)`：

```java
return PageConverter.toPageResult(
        page, order -> toResponse(order, persistService.itemsOf(order.getOrderNo()), null));
```

`toResponse` 在 lambda 里逐单执行，一页 25 单就是 25 条 `SELECT ... FROM t_order_item
WHERE deleted = 0 AND (order_no = ?)`。单条走 `idx_order_no` 只要零点几毫秒，所以这个接口
从来不"慢"，测耗时永远测不出来——问题是语句数等于页大小，池连接占用和网络往返是 N 倍。

先把它量出来：用 `performance_schema.events_statements_summary_by_digest` 取所有含
`t_order_item` 的语句累计次数，请求 `/api/orders?pageNum=1&pageSize=25` 前后相减，
**改前正好 25**。

改法：

- `OrderPersistService` 加 `itemsByOrderNos(Collection<String>)`，一次 `IN (...)` 捞回整页明细，
  按 `orderNo` 分组返回。空集合直接返回空 Map，不碰数据库。
- `OrderService.myOrders` 先取 page，收集订单号，调一次批量方法，再用
  `getOrDefault(orderNo, List.of())` 拼 response——明细缺失时给空列表，不能让列表接口 500。
- 名字没用 `itemsOf(Collection)` 重载：和 `itemsOf(String)` 并存时，传 null 会编译歧义
  （`对itemsOf的引用不明确`），换成 `itemsByOrderNos` 既能过编译也读得出是批量。

单测 +4（order 47 → 51，总 217 → 221）：

- `OrderServiceRefundViewTest`：25 单只调一次批量方法、`itemsOf(String)` 一次都不调；
  批量结果里没有某单时该单 items 为空而不是抛异常。原来的
  `should_not_query_refund_for_each_order_in_list` 也要跟着改 stub——它原来 mock 的是
  `itemsOf(anyString())`，返回 null 会让新代码 NPE。
- `OrderPersistServiceTest`：三条明细按订单号分组成两组且保持返回顺序；空集合/null 不查库。
  这里还踩了个小坑：`LambdaQueryWrapper<OrderItemEntity>` 要求 `OrderItemEntity` 的 TableInfo
  先注册，否则 `MybatisPlus can not find lambda cache`，`@BeforeAll` 里补了一行。

新脚本 `scripts/verify-order-list-nplus1.py`（5 项，进 CI 第 30 步）：SQL 直造 25 单 + 25 条明细
（id 基准 9.06e18，比真实雪花大，按 id 倒序一定落在第一页），请求前记录 digest 计数，请求后
断言增量 ≤ 3，再断言 25 单都在、每单都有明细，最后清 0 残留。

实测：`t_order_item` 语句增量 **25 → 1**，每单明细正常。用旧代码跑这个脚本是 25，会红。

## 2026-12-13（第六十三轮）：订单回补任务每 60 秒扫一遍整张订单表

上一轮把僵尸清理的候选查询收干净了，顺着看订单服务的三个后台任务，发现其中一个的问题更基础：
**缺索引**。

`OrderPersistService.findStockReleasePending` 是库存回补重试用的：

```sql
WHERE status = 'CANCELLED' AND stock_released = 0 AND release_attempts < 3
ORDER BY id ASC LIMIT 50
```

`t_order` 上只有 `idx_status_create (status, create_time)` 和 `idx_user_id`。这条查询要的是
"某个状态 + 某个回补标记 + 按 id 有序"，两个索引都给不出，`order by id` 只能按主键正序扫。
而它的条件又极少命中——真实库里 CANCELLED 占八成多，其中 `stock_released=0` 的几乎为零
（取消时库存通常当场就补上了），扫穿了也捞不到几条。

20 万行实测：`Index scan on t_order using PRIMARY`，**扫 202729 行、129ms，返回 3 行**。
这个任务 60 秒跑一次，每轮从游标 0 开始，等于每分钟扫一遍整张订单表；订单表是增长最快的表，
耗时线性上涨。

加 `idx_release_pending (status, stock_released, id)`：两个等值条件定位到精确前缀，
`order by id` 由索引第三列提供，扫 3 行就停。同一次实测 **0.0275ms**（改前 129ms，差 4700 倍），
执行计划从 `Index scan on PRIMARY` 变成 `Index lookup on idx_release_pending
(status='CANCELLED', stock_released=0)`。

改动：

- `deploy/sql/01-schema.sql` 的 `t_order` 加 `KEY idx_release_pending (status, stock_released, id)`，
  带一行注释说明没有它只能扫穿。存量库需要手工执行一次：
  `ALTER TABLE t_order ADD KEY idx_release_pending (status, stock_released, id);`
- `scripts/verify-query-plan.py` 加订单侧 4 项（N1~N4）：造 20 万单（CANCELLED 88% 且都已回补，
  末尾 3 条待回补）、断言索引三列存在、断言执行计划走 `idx_release_pending` 且无 filesort、
  断言取一批 < 5ms。M 清理扩到三个库，`t_order` 也要 0 残留。
- 脚本原来的 `sql()` / `explain()` / `duration_seconds()` 都写死 `yichen_payment`，加了
  `schema` 参数才能查 `yichen_order`。

顺带体检了另外两条候选查询（都没动，结论记下来）：

- 关单 `findTimeoutUnpaid`：`status='PENDING_PAYMENT' AND create_time < ? AND id > ? ORDER BY id`
  ——优化器走 PRIMARY 正序扫，扫 2619 行拿到 50 条，4.2ms。
- 订单对账 `PaymentReconcileJob.fetchBatch`：同样形状，4.7ms。

这两条能接受，是因为超时未付的单会被关单任务及时消费，候选量始终很小；而且 id 与 create_time
正相关，正序扫+提前停代价可控。回补任务不一样：条件命中率极低但扫描范围是整张表，两者相乘就是坑。

实跑：`verify-query-plan.py` 18/18，N4 输出 `0.972ms（忽略索引、扫全表 321.8ms）`。

## 2026-12-13（第六十二轮）：僵尸清理的候选查询，优化器在两个坏方案之间摇摆

上一轮让僵尸清理能往下扫了，这一轮看它每一批是怎么把候选捞出来的。SQL 原来是：

```sql
WHERE status = 'WAIT_PAY' AND create_time < NOW() - INTERVAL 60 MINUTE AND id > 0
ORDER BY id ASC LIMIT 100
```

排序键是 `id`，但索引是 `idx_status_create (status, create_time)`。这两者对不上，优化器只有两条路：

- 走 PRIMARY 按 id 正序扫，边扫边过滤 `status='WAIT_PAY'`——第 29 步一次实测就是 `rows≈101046`；
- 走 `idx_status_create` 取出所有满足条件的候选，再 filesort 排序——同一次表上实测
  `Limit(19ms) → Sort(18.5ms) → Filter(rows=499)`。

哪个方案被选中取决于当次的选择性估算，**两个都是坏的**，而且下面那个会在候选变多时越来越慢。
这也解释了第 29 步 L 项为什么偶尔飘。

改成 `(create_time, id)` 双列游标，排序键和索引顺序对齐：

```sql
WHERE status = 'WAIT_PAY' AND create_time < NOW() - INTERVAL 60 MINUTE
  AND (create_time > ? OR (create_time = ? AND id > ?))
ORDER BY create_time ASC, id ASC LIMIT 100
```

同一份 20 万行、500 条候选的数据：`Limit(0.0451..0.121ms) → Filter(rows=100) → Covering index
range scan`，**没有 Sort**，扫到 100 条就在下发 limit 处停下。改前 18.5ms，改后 0.12ms。

改动：

- `PaymentPersistService.findZombieCandidates` 由 3 参改 4 参，条件换成上面的双列游标，
  排序改 `create_time asc, id asc`；javadoc 里写清为什么排序键不能用 id，带三组实测数字。
- `PaymentZombieCleanupJob` 的游标从一个 `long` 变成 `record Cursor(LocalDateTime createTime, long id)`，
  Redis 里的值从 `id` 改成 `createTime|id`。旧值（纯数字）解析时 `indexOf('|') <= 0`，
  打 warn 后从头开始——升级时最多多扫一轮，不会卡死。
- `PaymentZombieCleanupJobTest` 适配：候选 stub 补 `create_time`，游标期望值改成
  `"1970-01-01T00:08:20|500"` 这种形式。payment 89 个单测全过。

脚本同步（`verify-query-plan.py` 里的 SQL 是代码的副本，不同步等于测了个假东西）：

- `ZOMBIE_QUERY` 换成新写法；保留旧的 `ZOMBIE_QUERY_ORDER_BY_ID` 只做耗时对照，不参与断言。
- L 项从"没有 filesort"改成"走 `idx_status_create` **且** 没有 filesort"——只判 filesort 不够，
  走 PRIMARY 正序扫同样没有 filesort，但要扫穿全表。
- 新增 L2：僵尸清理取一批 < 5ms，日志里顺带打旧写法耗时。这里判绝对值不判倍数，
  因为旧写法被优化器选中 PRIMARY 时也能提前停，倍数完全看优化器心情，断言倍数会在 CI 上随机红。
- 项数 13 → 14。

实跑：

- `verify-query-plan.py` 14/14，L2 输出 `1.151ms（按 id 排序的旧写法 17.063ms）`。
- `verify-zombie-cleanup.py` 10/10，`verify-zombie-fairness.py` 6/6——游标值格式变了，
  这两个必须重跑而不是想当然，结果是公平性没被破坏。
- 手工确认游标落库格式：造 3 条僵尸单，`maxBatches=1&batchSize=2` 跑一批后 Redis 里是
  `2026-12-13T12:10:22|9051000000000000002`；再跑一批，扫的是第 3 条，前两条没被重复问，
  游标继续推到 `...|2131994601098977282`。

第一次推上去 CI 第 32 步（僵尸单清理的公平性）红了，本地是 6/6。查下来是脚本自己的坑，
跟这一轮的功能改动无关，但被排序键变化放大了：

- `wait_ready()` 重试下单时，每次 `place()` 成功都会留一条 `WAIT_PAY` 支付单，但原脚本只
  取消了"最后那条打通"的订单、只删了它的支付单。前面几次成功的探针单成了孤儿，落在窗口里，
  且比堵路单更早——第一轮先扫它们，配额被吃掉一条，最后一轮变成"正好一批"不满批、游标不清空。
  CI 上服务刚起、探针重试多，本地一次就通，所以只在 CI 上红。改成返回全部探针单，逐个取消 + 清理。
- 排序键从 `id` 换成 `(create_time, id)` 后，"造数的先后"不再等于"扫描的顺序"。原来靠 10 条堵路单
  先下单、3 条僵尸后插入来保证顺序，现在把两组的 `create_time` 显式写成 90 秒前 / 60 秒前，
  顺序不再依赖造数耗时。都压在 2 分钟内，避开主动查单任务的 2~30 分钟窗口。
- 顺手在 C 前打印窗口内按 `(create_time, id)` 排好的前 13 条单号，CI 再红时日志里直接有第一手证据。

加固后本地连跑两次都是 6/6，窗口内顺序是 10 条堵路单（同一秒、按 id 递增）在前、
3 条僵尸在后。

第二次推上去，第 32 步过了，第 39 步（Redis 挂掉降级）红了。本地连跑三次都是 6/6，B/C 项
停掉 Redis 后 1 秒内就降级成功。这一步没动过任何相关代码，判断是 CI runner 负载下的等待不足：
停 Redis 后 lettuce 的连接池要等坏连接暴露，本地一两秒，CI 上可能十几二十秒，而脚本只等 20 秒。
把 B/C 的等待放到 45 秒，D 项"500 瞬态"的重试从 6×2 秒放到 10×3 秒——503 一出现就停，
放宽的只是"还没暴露出来"那段的容忍度，不会放过真的没守住。

## 2026-12-13（第六十一轮）：二十几条真僵尸排在第 500 位，永远清不到

上一轮刚修完主动查单的"饿死"，转头看僵尸单清理（`PaymentZombieCleanupJob`），同一个毛病
但更严重——它不是慢，是**原地踏步**。

清理任务的容量是 `max-batches × batch-size`（默认 5×100=500）。`afterId` 每轮从 0 开始：

```java
long afterId = 0L;                       // 每轮都从 0
for (int batch = 0; batch < maxBatchesParam; batch++) {
    candidates = findZombieCandidates(minAge, afterId, batchSize);
    ...
    afterId = candidates.get(size - 1).getId();
}
```

队头要是堆了 500 条"清不动"的单，每轮捞到的都是这同一批，排在后面的真僵尸**一条也清不掉**，
多久都不会变。而"清不动"恰恰不是罕见情况：

| 订单状态 | 清理任务的判断 |
| --- | --- |
| `PENDING_PAYMENT` | 不能动（用户可能正在付款） |
| `PAID` | 不能动（历史不一致，得人工看） |
| 查不到 | 不能动（"不知道"≠"可以清"） |

库里几千条待支付单里，这三种加起来很容易凑够 500 条。

### 不能简单地把"清不动的"跳过

`PENDING_PAYMENT` 的单 15 分钟后会超时关单，那时它就变成可清理的了。如果给这类单打个"永不检查"
的标记，等于把它们永久漏掉。所以还是用游标：跳过也推进，但扫到底之后清空游标，下一轮从头再看一遍。

### 游标规则（照抄主动查单那一套）

| 情形 | 游标 |
| --- | --- |
| 每批处理完（不管关掉还是跳过） | 推到最后一条的 id |
| 不满一批 / 没有候选 | 清空，下一轮从头 |
| 一条候选的 id 为 null | 清空（不能拿它当游标，否则原地踏步） |
| Redis 读不到 / 值解析失败 | 当成 0，降级回每轮从头扫 |

关键在于**"跳过也推进"**：skip 是"这一轮判断为不需要动"，不是失败。卡在它身上就是队头堵塞。
真正的失败（订单服务抛异常）也只是跳过一次，下一轮从头再来时会再遇到它。

### 一条 warn

改完之后，游标会一直往前推，但"永久清不动"的单（订单 PAID 的脏单）每清空一圈还是会被问一次。
所以 `closed == 0 && scanned > 0` 时打一条 warn，让人知道队头被堵了、该人工处理了：

```
僵尸支付单清理：本轮扫描 10 条一条都没关（跳过 10，失败 0），队头可能被清不动的单堵住
```

### 怎么用小数据复现

默认要造 500 条堵路单，每条都得是一个**真实存在的在途订单**（支付单有
`uk_order_status (order_no, status)` 唯一约束，不能共用订单号），下单 500 次要跑好几分钟。

所以给手动触发接口加了 `batchSize` 参数，把一轮压到 2×5=10 条，10 个订单就够：

```
10 条堵路单（订单 PENDING_PAYMENT，id 小）← 一轮容量正好被它们吃满
 3 条真僵尸（订单号不存在，id 大）       ← 排在第 11~13 位
```

### 实测（`scripts/verify-zombie-fairness.py`，6/6）

```
第 1 轮：扫描=10 关闭=0 跳过=10        ← 容量全给了堵路单
第 2 轮：扫描=3  关闭=3 跳过=0         ← 从游标接着扫，3 条僵尸全清掉
E 堵路单 10 条仍 WAIT_PAY（没误伤）
F 扫到底后游标清空（EXISTS=0）
```

负向（把 `loadCursor()` 换成 `return 0L`）→ 4/6：D 红（第 2 轮还是扫那 10 条，关闭=0）、
F 红（游标还在）。

### 三个自己踩的坑

1. **定时任务会抢跑**。第一版把造数的 `create_time` 推到 70 分钟前，定时任务（5 分钟一轮、
   min-age=60）在我插完 3 条真僵尸之后就把它们关了——"第二轮才该清掉"这个观察点直接没了。
   改成造数用当前时间、手动触发传 `minAgeMinutes=-1`，定时任务的 60 分钟窗口就扫不到它们了。
2. **`finally` 删不掉造数**。堵路单是真实下单产生的，订单号由订单服务生成、带不上脚本的前缀，
   第一版按 `order_no LIKE 'OD-<TAG>-%'` 删，一条都没删掉。跑两次之后库里积了 20 条老 WAIT_PAY，
   下次跑第一轮先扫到它们。改成把 `paymentNo` 记在内存里、按它删。
3. **本地绿、CI 红——脚本不该假设库是干净的**。`minAgeMinutes=-1` 是为了躲开定时任务的 60 分钟
   窗口，代价是它会把**库里所有**待支付单都扫进来。CI 里前面的步骤（主动查单那两步）造过待支付单，
   留下的那些一进窗口就把一轮 10 条的容量吃光，第 2 轮扫到的还是它们，"摸到真僵尸"自然不成立。
   本地库是干净的，所以完全没暴露。修法是不再假设：开跑前把环境里已存在的 WAIT_PAY 单
   `create_time` 挪到 2 天后（备份到 `t_payment_ctime_bak_zf`），结束时按备份还原。
   本地造 100 条残留复现：遮蔽前第 1 轮就能看出容量被吃满，遮蔽后 6/6，还原后 `create_time`
   与原值逐条一致。

单测 payment 83 → 89（6 个游标用例），总 211 → 217。


## 2026-12-13（第六十轮）：渠道慢下来之后，最老的单永远轮不到

第五十七轮把主动查单的排序从 `id desc` 改成 `create_time desc, id desc`，理由是
"从最新的单开始查，最新的钱风险最高"。这一条本身没错，但它漏了一个前提：**一轮查得完**。

渠道慢到 1 秒/笔时，20 秒预算只能查 20 笔。窗口是 [now-30min, now-2min]，积压 100 笔时：

| 轮次 | 倒序（旧）覆盖 | 正序 + 游标（新）覆盖 |
| --- | --- | --- |
| 第 1 轮 | n=82~100 | n=1~16 |
| 第 2 轮 | n=81~100（**又是最新那批**） | n=17~36 |
| 第 3 轮 | n=81~100（**还是**） | n=33~56 |

n 越小越老。倒序时最老的 80 笔三轮一次都没被查过，而 n=1 是 25 分钟前建的，
5 分钟后就滑出窗口——回调真丢了，也再没人补。

### 为什么倒序的理由已经不成立了

第五十轮改倒序，是为了绕开"1779 条僵尸占死队头"。那时候**没有 `max-age-minutes` 上限**，
僵尸永远留在队头。后来加了这个上限，僵尸根本进不了窗口，倒序的理由就没了。

而正序在"查不完"时的表现更好：被跳过的是最新的单，它们还在窗口里，下一轮还有机会；
倒序被跳过的是最老的，它们马上滑出窗口，直接丢掉。

### 光改正序不够：还要游标

正序但每轮从零开始，第二轮还是同一批最老的单，照样不推进。游标存 Redis
（`yichen:payment:query:cursor`，值 `createTime|id`，TTL 1 天）：

- 每轮从游标开始，扫到底（不满一批）就清掉，下一轮重新从头
- **游标只推进到"连续成功"的最后一条**：某条渠道抛异常，游标停在它之前，
  下一轮会重试它。越过去等于永久丢掉（和库存对账的水位规则一样）
- 被预算掐断时同样只推进到已成功的最后一条
- Redis 不可用时读不到游标 → 从头开始，等于降级回原来的行为

正常场景窗口里只有几笔，一轮扫完，游标每轮都是空的——行为和加游标之前完全一样。

### 实测（`scripts/verify-query-fairness.py`，4/4）

造 100 笔单，create_time 从 25 分钟前到 3.5 分钟前均匀分布，渠道 1 秒/笔，连跑三轮：

```
第 1 轮：扫描=16 截断=True 耗时=20.0s 覆盖 n=1~16
第 2 轮：扫描=20 截断=True 耗时=20.1s 覆盖 n=17~36
第 3 轮：扫描=20 截断=True 耗时=20.1s 覆盖 n=33~56
C 最老的 20 笔必须被查到 ✓
D 相邻两轮不能反复查同一批 — 重复 4 笔 ✓
```

第 3 轮多出的 4 笔是定时任务推进游标时查的——两边共享游标，都在往前推。

改之前同一脚本是 2/4：C 红（最老的 20 笔一笔没覆盖），D 红（相邻两轮重复 39 笔）。

### 加了个查询计数

查单在渠道返回"没付"时不改任何状态，库里没有痕迹——想知道"被跳过的是哪一批"，
只能在渠道侧记账。`MockChannelQueryGateway` 加了个每单查询计数，
`GET /internal/mock-channel/query-counts` 能读出来，脚本靠它算覆盖范围。

### 一个测试上的坑

`newRunner()` 里装了"没有游标"的默认桩，如果测试先设游标桩、再调 `newRunner()`，
默认桩会把游标桩覆盖掉——表现是"游标设了但没生效"。反过来先建 runner 再设游标就对。

单测 payment 79 → 83（4 个游标用例），总 207 → 211。


## 2026-12-13（第五十九轮）：主动查单的 20 秒预算，实际跑了 50 秒

第五十三轮修过一件事：payment 作为 Feign 调用方，超时、预算、线程池三个默认值全是坑，
其中"预算只在批末检查"是指——一批 50 条，每条按读超时 2 秒算就是 100 秒，等批末再检查
等于没有预算。当时一起把 `PaymentZombieCleanupJob` 改对了（它的注释现在写着"预算必须在
每一条之前检查"）。

**主动查单漏了。** 同一个毛病在同一个服务里躺了六轮。

### 缺陷

`PaymentQueryJob` 的循环是"捞一批 → 整批处理 → 检查预算 → 翻页"，预算检查在批末。
一批 50 条，渠道每笔 1 秒就是 50 秒，而配置的预算写的是 20 秒。

还有一处附带问题：`scanned += waiting.size()` 是在整批处理**之前**加的，中途退出会报出
"扫描 50"而实际只处理了个位数。

### 改法

抽出 `PaymentQueryRunner`，和 `RefundRetryRunner` 同一个结构：预算检查下沉到每一条之前，
`scanned` 改成逐条累加，`runOnce()` 返回 `{scanned, paid, truncated}`。`PaymentQueryJob`
瘦成调度壳（`@Scheduled` 五行），这样关掉定时任务后手工还能跑——顺手补了
`POST /internal/payments/query/run`，之前只有定时任务，验证脚本要等 60 秒，等不准。

### 实测（`scripts/verify-query-budget.py`，6/6）

造 100 笔窗口内待查单，用 `yichen.payment.mock-query-delay-millis` 把渠道调慢：

| 场景 | 扫描 | 截断 | 耗时 |
| --- | --- | --- | --- |
| 渠道 0ms | 100 | 否 | 0.2s |
| 渠道 1000ms/笔 | **20** | **是** | **20.0s** |
| 恢复 0ms | 100 | 否 | 0.0s |

按批末检查的老实现，第二行会是"50 笔 / 50 秒"。第三行证明延迟开关是每请求现读
Environment 的，不是启动时缓存。

### 负向

把预算检查挪回批末，跑单测：`should_truncate_before_any_item_when_budget_already_spent`
（期望 0，实际 2）和 `should_truncate_mid_batch_when_channel_is_slow`（期望 1，实际 3）
两项红。恢复后 12/12。

### 顺带确认的两件事

- **时钟**：宿主 / payment / order / MySQL 四方时间差在 1 秒内（都是 CST，Java 侧
  `Asia/Shanghai`，MySQL `SYSTEM`）。窗口是 2~30 分钟，1 秒的偏移不会造成漏扫，
  所以"把窗口计算下推到 SQL 用 NOW()"没必要做。
- **改造后的一个真实取舍**：一轮被预算掐断后，下一轮还是从最新的单开始。如果窗口内
  持续有几十笔单、渠道又一直慢，靠后的单会一直轮不到。这是"最新优先"的既有设计
  （最新单的钱风险最高），且渠道恢复后一轮能扫 500 笔、积压立刻清空，所以没改。

单测 payment 77 → 79（`PaymentQueryRunnerTest` 12 个，含 2 个预算边界），总 205 → 207。


## 2026-12-12（第五十八轮）：那 26ms 花在一个没人调的方法上

上一轮收尾时我看到 `countStaleWaiting` 要 26ms，比主查询还慢，记了"下一轮量清楚它
花在哪"。结果是：**它没有调用方**。第五十七轮把翻页改成 `(create_time, id)` 双游标、
用 `waiting.size() < batchSize` 判断扫完一圈之后，这个方法就没人用了，只是没删。

一行 `grep` 就能确认的事，差点变成一轮"给死代码扩覆盖索引"的工作。删掉。

### 顺手修掉真正会咬人的地方

删死代码这件事本身太轻，但它提醒我一件事：上一轮我**被自己造的 20 万行数据害过一次**
（`verify-pay-query.py` 11/12）。于是去查 `verify-query-plan.py` 的数据清理时机：

清理只在三处显式调用——开头、B 造数失败时、末尾。**中间没有任何兜底**。而这个脚本
一次要往库里塞 30 万行（10 万退款 + 20 万支付），中途任何一个 `sql()` 抛异常
（EXPLAIN 语法、连接超时、Ctrl-C）都会把这 30 万行留在库里。

改成 `try/finally`：

- `run_checks()` 里所有 `return finish()` 早退点都经过 `finally`
- `except KeyboardInterrupt` 单独接一遍，打一行"中断，正在清理造数…"
- `SIGTERM` 转成 `KeyboardInterrupt`——CI 超时杀进程、`timeout` 命令发的都是 TERM，
  不转的话 finally 不执行，这正是最需要兜底的场景
- `cleanup()` 改成返回删掉的行数，开头打印"清掉了上次留下的 N 行（上一次没跑完？）"，
  而不是默默再清一次

### 正负向验证

故障注入：在造完 20 万支付单之后插一句 `raise`，模拟"EXPLAIN 阶段挂了"。

| 版本 | 退出码 | t_payment 残留 |
| --- | --- | --- |
| 无 finally（改造前） | 1 | **200000 行** |
| 有 finally（改造后） | 1 | **0** |

残留检测也验了：手工塞 500 行 `RF-QP-LEFTOUT-` 进去，脚本开跑第一行就打印
"注意：清掉了上次留下的 500 行造数（上一次没跑完？）"，随后 13/13。

### 一个没法在本地验证的地方

`SIGTERM` → `KeyboardInterrupt` 这段在本机验不了：这个执行环境里 `kill` 根本送不进
子进程（`kill -TERM` 一个 `sleep 20` 的进程，耗时仍是 20 秒；从 Python 里
`Popen.send_signal` 也一样），handler 连一次都没被触发过。代码按 PEP 475 的语义是对的，
CI 上会生效，但**我没有本地证据**，只能如实记下。

回归：`verify-query-plan.py` 13/13。`mvn verify` BUILD SUCCESS，单测仍是 205。


## 2026-12-12（第五十七轮）：主动查单在扫穿全表

上一轮把 `t_refund` 的索引查清楚后留了个尾巴：`t_payment.findStaleWaiting` 用的
`idx_status_create` 提供不了 `order by id` 的顺序，多半也在 filesort。这轮验了。

### 猜错了：不是 filesort，是扫穿全表

造 20 万支付单（2 万落在最近 60 分钟），窗口内约 2900 笔。实际情况：

```sql
where status in ('WAIT_PAY','CLOSED') and create_time between ...
order by id desc limit 50
```

`EXPLAIN` 显示 `key=PRIMARY, rows=100899, Extra=Using where; Backward index scan`——
优化器压根没用 `idx_status_create`，它觉得主键倒序扫更快。**实测 404ms**。

为什么估错：它按 `filtered` 估算"扫 141 行就够 50 条"，但满足条件的行集中在时间窗口里，
倒序按 id 扫时它们散布在 20 万行各处，实际要扫 10 万行才凑够 50 条。

### 三种改法实测

| 改法 | 计划 | 耗时 |
| --- | --- | --- |
| 现状 `order by id desc` | PRIMARY 反向扫，rows≈10 万 | **404 ms** |
| `FORCE INDEX (idx_status_create)` + 原排序 | 索引 + filesort 2896 行 | 14 ms |
| **`order by create_time desc, id desc`** | 自动选 idx_status_create，rows=2896 | **12.5 ms** |

选第三种：不用改索引、不用 force hint（MyBatis-Plus 也没法在表名后插 `FORCE INDEX`），
代价只是把排序键换成 `create_time desc, id desc`。雪花 id 与 create_time 同向，
"从最新开始"的语义没变，id 作第二键保证同秒稳定。

### 游标必须跟着排序键走

排序改成 `(create_time desc, id desc)` 后，原来只带 `beforeId` 的游标就不成立了——
跨秒边界时 `id < beforeId` 会跳过或重复同一秒里的单。改成双游标：

```sql
and (create_time < :t or (create_time = :t and id < :id))
```

`PaymentQueryJob` 记住末行的 `(create_time, id)` 一起传。顺带加了一条保护：
末行没有 `create_time` 时直接停，否则游标永远停在原地——死循环。

### 脚本扩到 13 项

`scripts/verify-query-plan.py` 加了支付侧 5 项（I~M）：造 20 万行、断言走
`idx_status_create`、`IGNORE INDEX` 后慢 5 倍以上、僵尸清理没有 filesort、清理。

实测 13/13：J 显示 `rows_examined≈2896`（之前 100899），K 是 **60ms → 522ms（9 倍）**。

负向：把脚本里的对方 SQL 换回 `order by id desc` → **J/K 红**，11/13。
J 直接说"实际用了 PRIMARY，rows≈100969（主键倒序扫会在积压时扫穿全表）"。

### 一次自己造成的假红

第一次跑 `verify-pay-query.py` 有 1 项失败。不是代码问题——我手工造的 20 万支付单
还留在库里，其中 2 万笔落在查单窗口内，把脚本的真实测试单挤到了 500 笔之后，
那一轮的批次预算没轮到它。清掉造数、等一轮任务跑完，12/12。

教训：**手工造的验证数据必须带走**，不然下一个脚本替你收尸。

回归：`verify-pay-query.py` 12/12、`verify-zombie-cleanup.py` 10/10、
`verify-close-sync.py` 7/7、`smoke.py` 26/26。单测 payment 76 → 77
（新增"末行没有 create_time 不翻页"），总 204 → 205。


## 2026-12-12（第五十六轮）：那条每 60 秒跑一次的 SQL，其实在扫全表

上一轮把退款重试改成按 `update_time` 捞单，这轮问一句：它走索引吗？

### 先造数据，不然什么都看不出来

`t_refund` 只有 97 行，`EXPLAIN` 看不出问题（`rows=2`，随便怎么选都很快）。
按真实分布造 20 万行——REFUNDED 80%、FAILED 15%、REFUNDING/REQUIRED 各 5%——
才暴露出真相：

| 索引 | 用到的 key | 排序 | 耗时 |
| --- | --- | --- | --- |
| 只有 `idx_status` | idx_status | `Using filesort` | 75 ms |
| `(status, update_time)` | idx_status_update | **仍然 filesort** | 78 ms |
| `(update_time)` | idx_update_time | 无 filesort | **3.0 ms** |

每 60 秒一次、扫 3.7 万行、在内存里排序——这不是"能跑"，是"数据一多就拖慢整条调度线程"。

### 直觉错了：复合索引没用

第一反应是加 `(status, update_time)`：过滤和排序都有了啊。实测**一点用没有**，还是 filesort。

原因：`status IN ('REQUIRED','REFUNDING')` 会被拆成两个区间，每个区间内 update_time 有序，
但两个区间合并后不保证**全局**有序，所以 MySQL 还是要把结果捞出来排序。索引的第二个列
只有在前一列是等值条件时才提供排序能力。

单列 `(update_time)` 才行：索引本身按时间有序，`limit 50` 取到就停，根本不用扫完。
代价是 `rows_examined≈5 万`（筛选性差），但因为有序 + limit，实际只回表 50 次。

### 脚本怎么验

`scripts/verify-query-plan.py` 8 项。关键设计是**耗时断言自校准**：

```sql
SELECT ... LIMIT 50                                -- 走索引
SELECT ... FROM t_refund IGNORE INDEX (idx_update_time) LIMIT 50   -- 模拟没索引
```

断言后者至少慢 3 倍。写死毫秒阈值在 CI 上要么假红要么形同虚设——机器快慢差很多。
实测有索引 3.9ms、忽略索引 109.8ms，28 倍，怎么抖都能过。

另外三项是结构性的：EXPLAIN 的 `key` 必须是 `idx_update_time`、`Extra` 不能有 filesort、
返回的 50 行必须都是待退款且 `attempts < 3`（语义别测错）。

负向：把索引换成 `(status, update_time)` → **A/C/D 红**，2/5，D 直接说
"排序仍在内存里做，行数一多就会拖慢"。这正是"看着合理的索引"最坑的地方。

### 顺带发现

`t_payment` 的 `findStaleWaiting` 是 `status IN (...) + create_time 范围 + order by id desc`，
现有 `idx_status_create (status, create_time)` 同样提供不了 id 顺序，多半也在 filesort。
下一轮验，不在这轮一起改——一次一个。

结论一句话：**加索引之前先 EXPLAIN，别按直觉加复合索引。**

## 2026-12-12（第五十五轮）：退款重试里，最老的单永远轮不到

上一轮末尾记了一笔"`findRetryable` 还是 `orderByAsc(id) + limit 50`"，这轮补上。

### 为什么 id 当排序键是错的

```sql
where status in ('REQUIRED','REFUNDING') and attempts < 3
order by id asc limit 50
```

id 是雪花号，**永不变**。所以只要队头那批单长期失败（渠道持续拒绝，或者每轮预算
只够做前几笔），它们每一轮都会被重新选出来，后面的单一次都轮不到。
这和第五十轮的支付查单、第四十九轮的库存对账是同一个病，只是换了个表。

### 修法：换个会变的排序键

`update_time` 每次状态变化都会刷新（表上是 `ON UPDATE CURRENT_TIMESTAMP`，
连"抢执行租约"都会刷新），所以一张单失败一次就自动排到队尾——天然轮转：

```sql
order by update_time asc, id asc limit 50
```

再配 `min-gap-seconds`（默认 30）：刚动过的单先跳过，避免同一笔在相邻两轮里被反复选中、
等于没轮到别人。id 只作同秒兜底，保证顺序稳定。

顺带把重试逻辑从 `RefundRetryJob` 抽到 `RefundRetryRunner`：定时任务带
`@ConditionalOnProperty`，关掉之后运维还想手工跑一轮，两处各写一份逻辑早晚跑偏。
现在 job 只剩 `@Scheduled`，手工触发走同一个 runner。

新接口 `POST /internal/refunds/retry/run` 返回 `{scanned, done, skipped}`——
排障时"再跑一次看看"终于能做，验证脚本也有了确定的触发点（否则只能干等 60 秒）。

### 实跑 7/7

造 60 笔可选单，**故意让 id 与 update_time 反着排**：i=0 的 id 最小但只是 141 分钟前，
i=59 的 id 最大却最老（200 分钟前）。两种排序会选出完全不同的 50 笔，脚本才分得清。

| 项 | 断言 | 实测 |
| --- | --- | --- |
| A | 重试接口就绪 | scanned=0 |
| B | 造 60 笔可选单 | REFUNDING=60 |
| C | 一轮取 update_time 最老的 50 笔 | scanned=50，恰好 ORD-10~59 |
| D | update_time 最新的 10 笔原封不动 | 仍是 ORD-00~09 |
| E | 刚更新过的单被 min-gap 拦住 | scanned=0 |
| F | update_time 挪旧后立刻被处理 | scanned=3 done=3 |
| G | 测试数据已清理 | 无残留 |

负向（把 `orderByAsc(updateTime)` 换回 `orderByAsc(id)`）：**C/D 红**，5/7。
失败信息直接指出问题——"已退款 50 笔，其中 ORD-00~01…（期望恰好是 ORD-10~59）"，
即按 id 序号先做完了最新那批，最老的 50 笔留在队尾。

### 第一次跑就红了一次，是脚本自己错

第一版我把 id 和 update_time 排成同向（i 越大越新），结果新旧两种排序选出同一批，
C/D 看着"红"其实是期望写错了。改成反向排列后才真正区分开——这也说明
**对照数据的排列方式本身就是测试的一部分**，排错了等于没测。

回归：`verify-refund.py` 6 组、`verify-refund-timeout.py` 10/10、
`verify-payment-feign-timeout.py` 8/8、`smoke.py` 26/26。单测 payment 74 → 76
（新增 `RefundRetryRunnerTest` 5 个，删掉旧的 `RefundRetryJobTest` 3 个），总 202 → 204。

## 2026-12-12（第五十四轮）：退款超时之后，我们不知道钱退没退

上一轮把 payment 调下游的超时补齐了。这轮轮到退款本身——`RefundService.execute` 里
`refundGateway.refund(...)` 是一句裸调用，没有任何时间约束。

### 一个 60 秒的缝

`RefundPersistService.tryAcquireExecution` 给的执行租约是 60 秒：抢到租约才能调渠道，
租约到期别的线程就能再抢。渠道卡 61 秒会怎样？

1. 线程 A 调渠道，卡住；
2. 60 秒后租约过期；
3. 线程 B（定时重试或用户重试）抢到租约，**再调一次渠道**。

这不是重试，是重复退款。真金白银。

### 修法：超时 + "结果未知"是一个独立状态

1. `callChannel` 用虚拟线程跑渠道调用，`future.get(channelTimeoutMillis)` 给硬上限
   （`yichen.refund.channel-timeout-millis`，默认 5 秒），超时 `cancel(true)`；
2. 构造器里校验 **超时必须严格小于租约**，配错直接启动失败：

```java
if (channelTimeoutMillis >= RefundPersistService.EXECUTION_LEASE_SECONDS * 1000) {
    throw new IllegalStateException("... 否则超时前租约已过期，会产生重复退款");
}
```

3. 最关键的一点：**超时不能当失败处理**。原逻辑失败要 `recordFailure`
   累加 attempts，到上限转 FAILED——但"超时"意味着我们不知道钱退没退，
   下次自动重试可能就是第二次退款。

   所以新增状态 `UNKNOWN`：
   - `markUnknown` 置状态、退出自动重试队列（`findRetryable` 只捞 REQUIRED / REFUNDING）；
   - `execute` 遇到 UNKNOWN 直接拒绝，不再打渠道；
   - 只能人工去渠道后台确认，再调 `POST /internal/refunds/{refundNo}/resolve?status=REFUNDED|FAILED`
     落定；`GET /internal/refunds/unknown/count` 看还有几笔悬着。

4. 顺带给 `RefundRetryJob` 加时间预算（`max-duration-millis: 20000`，每条之前检查）。
   单笔最坏 5 秒，一批 50 笔就是 250 秒，不设预算这条调度线程会被按死。

### 为了能验证，给模拟渠道加了延迟开关

`yichen.refund.mock-delay-millis`，每请求现读 `Environment`（和上一轮 order 那个延迟开关
同一套路），Nacos 改完立刻生效，默认 0。顺带把 `mock-fail-times` 也改成现读——
它原来是 `@Value` 注入，改配置必须重启。

### 实跑 10/10

| 项 | 断言 | 实测 |
| --- | --- | --- |
| A | 支付链路就绪 | 通过 |
| B | 渠道正常能退成 | REFUNDED，0.1 秒 |
| C | 超时接口明确回"结果未知" | HTTP 502，5.0 秒 |
| D | 状态落在 UNKNOWN | attempts=1 |
| E | 渠道超时真的生效 | 5.0 秒返回（渠道要 8 秒） |
| F | 已退出自动重试队列 | findRetryable 条件查不到 |
| G | 再执行被拒 | HTTP 409，仍是 UNKNOWN |
| H | 人工落成 REFUNDED | 状态与退款时间都写上 |
| I | 已收尾的单不能再改 | HTTP 409 |
| J | 能查到还有几笔悬着 | unknown/count 可用 |

负向：把 `callChannel(refund)` 换回裸调用 → **C/D/E/G/H 五项红**，5/10。
最刺眼的是 E：`8.1 秒 —— 跟着渠道等完了，超时没生效`，正是这个修复要挡的状态。

### 一个踩到的坑：Nacos 删配置不会回滚客户端

脚本第一版在"原来没有这个 dataId"时走 `delete_nacos`。跑完 `verify-refund.py`
突然 7 项红——`执行退款成功` 收到 `502 退款渠道超时，结果未知`。

原因：删 dataId 只是服务端没了，客户端**不会收到推送**，Environment 一直留着上次的
8000。之后所有退款都被判超时。修法是收尾必须显式发布一份 `delay: 0`，让客户端收到推送。
这条对运维同样成立：改过 Nacos 再删掉，不等于回到代码里的默认值。

回归：`verify-refund.py` 6 组全过、`smoke.py` 26/26、`verify-refund-timeout.py` 10/10、
`verify-payment-feign-timeout.py` 8/8。单测 payment 70 → 74（新增 4 个），总 198 → 202。

### 补：CI 红在一个跟本轮无关的脚本上

推上去 CI 红在第 34 步「Redis 挂掉降级」，本地跑同一个脚本 6/6 全过。

原因是脚本里写死 `time.sleep(3)` 等"连接池把坏连接暴露出来"。实测这个窗口不是 3 秒：

```
[PASS] B Redis 停：库存查询降级查库 — status=200 available=58（数据库 58），等了 8.0 秒
[PASS] C Redis 停：商品详情降级查库 — status=200，等了 8.1 秒
```

Redis 停掉后要 8 秒左右，查询才从"抛异常/500"转成"降级查库 200"。3 秒是撞运气，
本地这次刚好在窗口内切完了，CI 机器慢一点就越线。这类假红最耗人——查半天代码，
问题在一个 sleep。

改成轮询：B/C/E/F 都探到成立为止（各 20~25 秒上限），D 只容忍一种瞬态——
500 可以重试，200 立刻判死（那是真的没守住幂等），503 是唯一正确答案。
每项把等待耗时打出来，下次一眼能看出是"慢"还是"坏"。

## 2026-12-12（第五十三轮）：payment 第一次调别人，一条 fsync 都没配

上一轮 payment 开始调 order（清理僵尸单要问订单状态），加了 `@EnableFeignClients`
和 `yichen-common-openfeign` 就完事了。这轮顺着问了一句：**它调用别人的时候，
卡住了会怎样？**

答案：什么都没配。`spring.cloud.openfeign` 一段都没有。

### 三处默认值，一处比一处要命

| 没配的东西 | 默认值 | 后果 |
| --- | --- | --- |
| `read-timeout` | 60 秒 | 一次订单状态查询最坏等一分钟 |
| 时间预算 | 只在**批末**检查 | 一批 100 条，一条卡住，20 秒预算形同虚设 |
| `task.scheduling.pool.size` | **1** | 三个 `@Scheduled` 抢一个线程 |

第三条最要命。payment 有三个定时任务：主动查单（60 秒）、退款重试、僵尸清理。
一个线程意味着清理卡在下游超时上时，**退款重试停摆——用户退不到钱**。

### 修法

1. `application.yml` 加 `spring.cloud.openfeign`：connect 500 / read 2000；
2. `resilience4j.timelimiter.timeout-duration: 2s`（这个后面单独说）；
3. `spring.task.scheduling.pool.size: 3`；
4. `spring.cloud.openfeign.circuitbreaker.enabled: true` + `resilience4j.circuitbreaker`
   （20 次窗口、50% 失败率、开闸 10 秒、自动半开）；
5. `PaymentZombieCleanupJob` 的预算检查从批末挪到**每一条之前**。

### 撞出来的第一个坑：开了熔断，服务直接起不来

加上 `circuitbreaker.enabled: true` 后 payment 启动失败：

```
No fallbackFactory instance of type OrderInternalClientFallbackFactory
found for feign client orderInternalClient
```

`OrderInternalClientFallbackFactory` 是 `@Component`，但它住在 `com.yichen.api.client`，
而 payment 的组件扫描根是 `com.yichen.payment`——扫不到。

为什么 order 没这个问题：order 的启动类写了
`@SpringBootApplication(scanBasePackages = {"com.yichen.order", "com.yichen.api"})`。
为什么 inventory 没这个问题：**inventory 没开 circuitbreaker**。legacy 模式下
`FeignClientFactoryBean` 直接在内部 new 一个工厂；一旦开熔断，
`FeignCircuitBreakerTargeter` 改成按类型去容器里找 bean，找不到就启动失败。

修法：payment 启动类也加上 `com.yichen.api`。

### 撞出来的第二个坑：read-timeout 写了也轮不到

配完 2 秒读超时，负向验证（把超时删掉）居然**还是通过**。翻日志才发现：

```
java.util.concurrent.TimeoutException: TimeLimiter 'OrderInternalClientstatusOfString'
recorded a timeout exception.
```

Spring Cloud CircuitBreaker 会给每次 Feign 调用套一个 **TimeLimiter，默认 1 秒**。
1 秒比 2 秒早到，所以 read-timeout 根本没机会触发——我以为在验读超时，
实际验的是 TimeLimiter。

不是 bug，但很危险：两个阈值打架，排查时一定找错地方。修法是把
`resilience4j.timelimiter.timeout-duration` 显式写成 2s，和 read-timeout 对齐。

### 实跑：8 项通过，负向 2 项红

怎么稳定制造"下游慢"：给 order 的内部状态接口加了个
`yichen.order.internal.status-delay-millis` 开关，**每请求现读 Environment**
（Nacos 改完立即生效，默认 0）。脚本通过 Nacos 把它设成 5000——比 2 秒超时大。

| 项 | 断言 | 结果 |
| --- | --- | --- |
| A | 下单链路就绪 | 通过 |
| B | 造 20 条僵尸单 | 20 条 WAIT_PAY |
| C | 慢下游下触发清理 | HTTP 200，没崩 |
| D | 读超时生效 | closed=0，扫描=10 跳过=10 |
| E | 整轮被预算兜住 | 20.2 秒（每条 2 秒，预算 20 秒） |
| F | 熔断开闸后立即放弃 | 第二轮 0.2 秒 / 第三轮 0.2 秒 |
| G | 调度线程分开 | scheduling-1 / 2 / 3 |
| H | 延迟撤掉后能恢复 | 20 条全 CLOSED，0.8 秒 |

负向 1：把 `read-timeout` 和 `timelimiter` 都放宽到 60 秒 → **D 红**（closed=4，
每条 5 秒"成功"返回）、**F 红**（每轮 20.2 秒，调用没失败熔断不开闸），6/8。

负向 2：删掉 `spring.task.scheduling.pool.size` → **G 红**（只剩 scheduling-1），7/8。

单测加 2 个：`stopsAtTimeBudgetEvenInsideOneBatch`（一批 100 条、每条 15ms、
预算 60ms → 只问三四条）、`keepsGoingAfterOneCallTimesOut`（一条超时算跳过，
不能把整轮带崩）。payment 68 → 70，总 196 → 198。

回归：`smoke.py` 26/26、`verify-zombie-cleanup.py` 10/10，`mvn verify` 全绿。

## 2026-12-12（第五十二轮）：把存量僵尸单清掉——但不是用一条 UPDATE

上一轮关单终于会关支付单了，僵尸单不再新生。可库里那 1786 条老记录一条没少：
订单 CANCELLED、支付单 WAIT_PAY。它们不影响正确性（时间窗早过，主动查单不会再问），
却让所有"待支付单数量"失真，每次排查都得先手工过滤掉。

**先想清楚为什么不能写 UPDATE。**

```sql
-- 看着能一行解决，实际不敢跑
update t_payment p join yichen_order.t_order o on p.order_no = o.order_no
   set p.status = 'CLOSED' where p.status = 'WAIT_PAY' and o.status = 'CANCELLED';
```

问题不在语法，在责任：跨库 join 里判断"订单是不是真关了"，没人复核、没有回滚、
没有记录。改错了只能靠下一次出事才发现。何况 `t_order` 里还有 2 条"订单 PAID、
支付单 WAIT_PAY"的历史不一致记录，这种 join 会把它们一起卷进去。

**改法：逐条去问订单服务，确认之后才关，每条留一行流水。**

### 三态返回，把"不知道"和"不存在"分开

`GET /internal/orders/{orderNo}/status` 返回 `OrderStatusDTO`：

| 情况 | 返回 | 清理任务的动作 |
| --- | --- | --- |
| 订单存在 | 真实状态 | 只有 CANCELLED 才清 |
| 订单不存在 | `status="MISSING"` | 清，记 `ORDER_MISSING` |
| 服务不可用 | **整个对象 `null`** | 跳过，不动 |

第三条最容易被写错：Feign 熔断的兜底如果返回一个空状态，任务就会把全库支付单当成
"订单不存在"批量清掉。所以 `OrderInternalClientFallbackFactory` 里 `statusOf` 明确返回
`Result.ok(null)`，任务侧 `status == null` 一律算"不知道"。连续 20 次查不到
（`UNKNOWN_ABORT_THRESHOLD`）就认为订单服务挂了，本轮直接收工，不再白打几百次。

### 三条安全线

1. **时间窗**：`min-age-minutes`（默认 60）。正在付款的单一定建在 60 分钟内，不能被碰到。
2. **查不到就跳过**：上面那条。
3. **条件更新**：`closeAsZombie` 是 `update ... set status='CLOSED' where payment_no=? and status='WAIT_PAY'`，
   返回 0 行说明这一瞬间用户付款了，不算关闭，也不写流水。

### 留痕：`t_payment_status_log`

新表 `(payment_no, order_no, from_status, to_status, reason)`，唯一键
`uk_payment_reason (payment_no, reason)`——重跑不会刷重复记录，`reason` 只有
`ORDER_CANCELLED` / `ORDER_MISSING` 两种。

配套索引 `t_payment.idx_status_create (status, create_time)`：候选查询是
`status='WAIT_PAY' and create_time < ? and id > ?` 正序翻页，没这个索引每次都要扫全表。

### 实现要点

- `PaymentZombieCleanupJob`：`batch-size 100`、`max-batches 5`、`max-duration-millis 20000`，
  正序 `id` 游标；定时跑（`initial-delay 90s`、`interval 300s`）之外，
  `POST /internal/payments/zombies/cleanup?minAgeMinutes=&maxBatches=` 可手动触发，
  返回 `{scanned, closed, skipped, failed}`。
- `PaymentPersistService.closeAsZombie`：条件更新 + 插流水在**同一个事务**里，
  不会出现"关了但没记账"或"记了账但没关"。
- `payment` pom 加 `yichen-common-openfeign`，启动类加
  `@EnableFeignClients(basePackages = "com.yichen.api.client")`——之前 payment 只发事件、
  不调别人，这是它第一次成为 Feign 调用方。

### 实跑：10 项通过，负向 2 项红

`scripts/verify-zombie-cleanup.py` 造 5 种数据（取消×3、在途、已付但挂 WAIT_PAY），
完整结果见 `docs/TESTING.md`。关键几步：

- 按 `minAgeMinutes=60` 跑 → 新造的 5 条一条不动；
- 放开到 `minAgeMinutes=0` 反复触发直到 `closed=0` → 3 条僵尸全关，在途单和已付单完好；
- 流水 reason 对得上、重复执行不重复记账、订单与库存一行未改。

**第一版脚本是假红**：断言"跑一次就清掉"，实际第一轮只扫 400 条就停——正序游标从 id 最小
开始，新造的 5 条排在 1786 条存量之后。这不是 bug 是真实现象，改成"反复触发直到收敛"
反而顺带证明了游标会随关闭自然推进（第 1 轮 400 条、第 2 轮 699 条），不会像第四十九轮
库存对账那样卡在最早那批。

负向验证：删掉 `resolveReason` 里的 `CANCELLED` 判断，任何"订单存在"都当成可清，
重跑 → **F、G 变红**（在途单和已付单被误清），8/10。恢复代码、`clean package`、重建镜像后回到 10/10。

回归：`smoke.py` 26/26、`verify-close-sync.py` 7/7、`verify-pay-query.py` 12/12，
`mvn verify` 196 个单测全绿。

### 没做和留下的

- 那 2 条"订单 PAID、支付单 WAIT_PAY"（`OD20261211154659380000`、`OD20261211154818380001`）
  **刻意不清**：`resolveReason` 对 PAID 返回 null。这是真不一致，得人工看钱去哪了。
- 没有一次性脚本清空全部：任务自己会跑，存量会逐轮消掉。本机服务重启后它 90 秒就
  自动清了 598 条，说明不需要人工干预。

## 2026-12-12（第五十一轮）：关单不关支付单，等于在给主动查单倒垃圾

上一轮把主动查单改成"倒序 + 30 分钟时间窗"，新单终于能排到队头了。但那只是把僵尸单挡在
窗口外——库里那 1784 条"订单 CANCELLED、支付单还 WAIT_PAY"的记录一条没少，而且每天都在涨。

顺着问了一句：这些僵尸是谁造的？

超时关单只做三件事：改订单状态、回补库存、发日志。**它从头到尾没碰过支付表**。
用户主动取消也一样。所以只要有过一次关单，就稳定产出一条僵尸单。

这就解释了一个怪现象：上一轮无论怎么调，`扫描=50 补单=0` 里的"50"永远是同一批单。
它们不是历史遗留，是每天都在新生的。

**修法：关单前先把支付单关死。**

`payment` 侧新增 `POST /internal/payments/by-order/{orderNo}/close`，内部顺序是
**先问渠道、再看库**：

| 渠道怎么说 | 支付单当前 | 动作 | 返回 |
| --- | --- | --- | --- |
| 已收款 | 任意 | 走 `applyChannelPaid` 补成 PAID | `status=PAID` |
| 查不到 | WAIT_PAY | 条件更新 WAIT_PAY → CLOSED | `closed=true` |
| 查询报错 | WAIT_PAY | 抛 503 | — |

`order` 侧关单流程变成：**close → 看返回 → 才 `markCancelled`**。

- 返回 `CLOSED`：支付单关死了，放心关订单；
- 返回 `PAID`：钱收了，`markPaid` 补付，不关；
- 返回 `null` 且有支付单号：payment 不可用，跳过这一轮（宁可晚关）；
- 返回 `WAIT_PAY`：条件更新 0 行，被并发改了，跳过。

为什么不在关单前"查一下状态"就算完：查和关之间有段空窗，用户正好在那一刻付款，
回调进来时订单已经被关了，只能退款。现在一次调用内部先问渠道再改库，空窗被压在服务端
一个方法里；渠道说收了钱就直接改补付，根本走不到关单。

用户主动取消是相反的顺序：**先取消、再 best-effort 关支付单**。取消是用户的即时操作，
不能因为支付服务抖一下就取消不了；万一没关掉，支付单还落在主动查单的 30 分钟窗口里，
用户真付了钱会被退款兜底。两边顺序不同是有意的，代码注释里写清了。

**验证**（`scripts/verify-close-sync.py`，7 项，约 130 秒）：

三个场景一起造、只等一轮关单任务：真没付款 / 渠道收了钱但回调没来 / 用户主动取消。

```
[PASS] C 主动取消后支付单同步关闭 — order=CANCELLED payment=CLOSED
[PASS] D 超时未付：关单同时关支付单 — order=CANCELLED payment=CLOSED
[PASS] E 超时但渠道已收款：改为补付，不关单 — order=PAID payment=PAID 无退款单
[PASS] F 没有新增僵尸支付单 — 1786 → 1786
[PASS] G 库存与订单状态对得上 — 60 → 59（已付那单扣减）
```

**负向验证**（把关单里的 close 去掉、直接 `markCancelled`）：4 项红。

```
✗ D 超时未付：关单同时关支付单 — order=CANCELLED payment=WAIT_PAY
✗ E 超时但渠道已收款：改为补付，不关单 — order=CANCELLED payment=WAIT_PAY 退款单=0
✗ F 没有新增僵尸支付单 — 1785 → 1787，多了 2 条
✗ G 库存与订单状态对得上 — 60 → 60 期望 59
```

E 那一行是这轮最值得看的一行：**钱收了、单关了、退款单 0 条**。不是"系统慢"，是那笔钱
在系统里没有任何痕迹了——支付单停在 WAIT_PAY，没人查它，也没人退。

动到的文件：
`yichen-api/.../dto/PaymentCloseResult.java`（新）、`.../client/PaymentClient.java` + 降级类（加 `closeByOrderNo`）、
`payment/controller/InternalPaymentController.java`、`payment/service/PaymentService.java`（`closeForOrder`，构造器加 `ChannelQueryGateway`）、
`payment/service/PaymentPersistService.java`（`markClosedIfWaiting`）、
`order/job/OrderTimeoutCloseJob.java`（close 替代 query）、`order/service/OrderService.java`（取消后 best-effort close）、
`PaymentCloseTest`（新，8 个）、`OrderTimeoutCloseJobTest`（+2）、`scripts/verify-close-sync.py`。

**CI 立刻红在"支付与关单竞态"上——而这正是这轮最容易漏的地方。**

第一个提交跑 CI，`verify-pay-close-race.py` 的 A 段挂了：订单已经超时关闭、用户随后在渠道
付了款，回调打进来拿到 **409「支付单状态不允许该操作」**。

原来的设计里，`applyChannelPaid` 遇到 CLOSED 一律拒绝。以前 CLOSED 是稀缺状态（只有历史数据），
拒了没事；这轮把关单和支付单接上以后，每一单超时关闭都会把支付单变成 CLOSED，
于是每一个"迟到的支付"都会被拒——**钱在渠道、账上写着"已关闭"，没有退款单，也没有人对账**。
比僵尸单严重得多：僵尸单只是扫不到，这个是真丢钱。

修法是把 CLOSED 当"当时确实没收到钱"，不是"以后也不许收钱"：

- `markPaidFromClosed`：CLOSED → PAID 的条件更新（和 `markPaidIfWaiting` 同一套写法）；
- `applyChannelPaid` 遇到 CLOSED 先核对金额，再拉回 PAID 并发 `PaymentSucceeded`；
- 订单侧 `PaymentSucceededListener` 发现订单已 CANCELLED，自动建退款单。

也就是说：**关单时问渠道说没收到 → 关掉；之后真收到钱 → 认账并退款**。两条路都不吞钱。

复跑：

```
场景 A：订单已超时关闭，随后收到支付成功
  关单后支付回调: 200
  12 秒后：订单 CANCELLED，库存 50
  已自动建退款单
```

单测里 `rejectsClosedPayment` 换成了 `revivesClosedPaymentWhenMoneyArrivesLate` 和
`returnsDuplicatedWhenClosedPaymentWasAlreadyRevived`——旧用例把错误行为固化成了断言，
这也是它没能提前发现问题的原因。

**CI 第二次红：主动查单只扫 WAIT_PAY，支付单一关就成死角。**

修完迟到支付，`verify-pay-query.py` 挂了三个断言：

```
✗ 三个场景都已落到 WAIT_PAY     WAIT_PAY/CLOSED/WAIT_PAY
✗ 支付单被补成 PAID（钱确实收了） CLOSED
✗ 自动建了退款单                 退款单 0 条，钱收了却没退
```

场景是"先取消订单、渠道后收款"。取消订单现在会把支付单同步关成 CLOSED，
而主动查单的 SQL 写的是 `status = 'WAIT_PAY'`——**这批单再也不会被问到**。
钱在渠道、账上 CLOSED，依旧是一条死路。

修法：把 `findStaleWaiting` / `countStaleWaiting` 的状态条件改成
`status in ('WAIT_PAY', 'CLOSED')`。扫到 CLOSED 的单、渠道说已收款，
就走上一步刚写的 CLOSED → PAID 改判，事件打过去、订单侧退款。

代价是每轮多打几次渠道接口（窗口内所有已关闭的单），换的是不漏钱。

修完 `verify-pay-query.py` 12/12、`verify-close-sync.py` 7/7、
`verify-pay-close-race.py` 通过、冒烟 26/26、库存对账 11/11。

这两次红连起来看，其实是同一件事的两面：

| 支付单状态 | 钱可能在渠道 | 谁来兜底 |
| --- | --- | --- |
| WAIT_PAY | 是 | 主动查单（回调丢失） |
| CLOSED | 是（关单后仍然付了） | 主动查单（本轮补上）+ 回调改判 |

只要"钱可能在渠道"，就必须有人定期去问；状态标签只决定问完之后怎么处理。

**没做的**：库里那 1786 条历史僵尸还在，它们的时间戳早已超出查询窗口，不会再被扫，但也
一条没清。清它们要么写一次性 SQL（`update t_payment set status='CLOSED' where ...`），
要么加个跨服务的清理任务——前者快但没留流水，后者规范但要再引一个 Feign 调用，
留到下一轮按"存量数据修复"单独做。

## 2026-12-12（第五十轮）：回调丢了，主动查单也救不回来——因为它永远排在队尾

上一轮清完孤儿流水，这轮想验"支付回调丢失"这条最贵的链路：用户在渠道付了钱，回调没送到，
订单停在待支付，15 分钟后被超时关单、库存回补——**钱收了，货没给，单还关了**。

`PaymentQueryJob` 早就在了：捞 `WAIT_PAY` 的支付单去渠道查，查到已收款就复用回调那条路径推进。
构造场景也不难，`MockChannelController.confirmPaid` 就是为这个准备的——调一次等于"用户在渠道
付了钱但回调不推"，注释写得很清楚。

按流程走：下单 → `confirmPaid` → 把支付单 `create_time` 往前挪 5 分钟绕过 2 分钟新鲜期 →
等 75 秒。

**支付单还是 WAIT_PAY。**

翻日志：

```
主动查单完成 扫描=50 补单=0
主动查单完成 扫描=50 补单=0
主动查单完成 扫描=50 补单=0
```

每轮扫 50 条、补 0 条，循环往复。查了一下队列：

| | |
|---|---|
| `WAIT_PAY` 支付单总数 | 1784 |
| 我们的单排第几 | **1784** |

`findStaleWaiting` 是 `orderByAsc(id) + limit 50`——**从最老的开始扫**。1784 条积压里
1779 条是"订单早就 CANCELLED、支付单却还 WAIT_PAY"的僵尸（关单时没同步关支付单留下的），
它们把队伍头部占死，新单永远在队尾。

**这和第四十九轮的库存对账是同一个 bug 模式**：分页从头扫 + 表只增不减 + 没有持久化水位。
上一轮丢的是"孤儿流水清不掉"，这一轮丢的是**用户的钱**。

**修法**：两个边界 + 倒序 + 单轮翻页。

- `max-age-minutes: 30` 上限。订单 15 分钟就超时关单了，比这老的问了也是白打渠道接口；
  更要紧的是它把 1779 条僵尸挡在窗口外。
- `orderByDesc(id)` 倒序。最新的单先进第一批，这正是真正需要注意的那批。
- 单轮翻页（`max-batches: 10`、`max-duration-millis: 20000`），窗口内的单一轮走完。
  `beforeId` 作为批间游标，不跨轮持久化——因为窗口内的单每轮都该重新问一遍。

改完实测：`扫描=2 补单=1`。不再是 1784。

**两条路径都验了**：

- 回调丢失 → 主动查单补成 PAID → 订单 PAID、支付单 PAID、`DEDUCT=1 ROLLBACK=0`（库存没被回补）。
- 订单先取消、渠道后收款 → 主动查单补成 PAID → order 侧消费时发现已 CANCELLED → **自动建退款单**
  `REFD61332F602AD4DDFAFB0 status=REFUNDED`。钱退回去了。

**新增脚本** `scripts/verify-pay-query.py`（13 项）。三个场景（回调丢失 / 取消后收款 / 超窗口）
**一起造、只等一轮**，把脚本压在 160 秒左右，而不是 3 × 75 秒。

**负向验证**：把 `max-age-minutes` 改成 120，E 段两项立刻红——
`超出时间窗的单不被查 订单状态 PAID`、`超窗口的支付单保持 WAIT_PAY PAID`。

**顺手记一个脚本坑**：A 段原来只看 `/actuator/health`。payment 刚重建时网关是健康的，
但 order 侧 Feign 熔断还没恢复，第一单直接 503，脚本在造场景阶段就崩了。改成用一个探针单
把 order→payment 整条链路走通再开始。

动到的文件：
`yichen-payment-service/.../job/PaymentQueryJob.java`（倒序 + 翻页 + 两个边界）、
`.../service/PaymentPersistService.java`（`findStaleWaiting` 加 `maxAgeMinutes` 和 `beforeId`）、
`.../resources/application.yml`（`max-age-minutes` / `max-batches` / `max-duration-millis`）、
`.../test/.../job/PaymentQueryJobTest.java`（7 → 9 个）、
`scripts/verify-pay-query.py`、`.github/workflows/build.yml`。

**没做的**：1779 条僵尸支付单不会自动清理，它们只是不再被查询。关单时同步关支付单要跨服务
调用，属于下一轮的事。

## 2026-12-12（第四十九轮）：对账任务做出来，才发现它清不掉自己该清的东西

第四十八轮收尾时库里躺着 7 条孤儿流水（有 DEDUCT、没订单），说好这轮做对账任务清掉。

设计不算复杂：order 加 `GET /internal/orders/{orderNo}/exists`，inventory 每 10 分钟扫一遍
DEDUCT 流水，订单确实不存在就回补并把 RECONCILE 流水记上。三条安全线——只碰 5 分钟前的
流水、查询失败返回 null 必须跳过、回补靠唯一索引幂等。

代码写完，编译通过，重建镜像，手动打接口。返回 `scanned=500, reconciled=5`。

**5 条。库里是 7 条。**

剩下两条是 11 号和 12 号的真实订单号，`t_order` 里确实没有。查了一下它们在流水中的位置：

```
DEDUCT 总条数          2256
OD20261211180702210001 的排名    1255
OD20261212091526910661 的排名    2251
```

一轮 `MAX_BATCHES_PER_RUN=10` × `BATCH_SIZE=50` = 500 条，按 id 升序从最小的开始扫。
流水表只增不减，所以每一轮扫到的都是**同一批最早的 500 条正常流水**，排在 1255 和 2251
位的孤儿永远轮不到。任务跑一年也清不掉——不光清不掉，还每轮白打 500 次 Feign。

**修法**：把扫描水位持久化到 Redis（`yichen:inventory:reconcile:cursor`，7 天 TTL），
下一轮从上轮结束处继续。三条细则：

- 水位只推进到**连续成功前缀**的最后一个 id。中间一旦出现"订单服务查不到"，后面的流水
  即便处理成功也不能越过去，否则那条失败的下轮再也没有机会。
- 超过 6 小时还查不到的流水允许放弃并推进（订单服务长期不可用），避免水位被一条坏数据
  永久卡死。
- `MAX_BATCHES_PER_RUN` 从 10 提到 400，首次全量扫描一轮就能把历史 2256 条走完。

改完重跑：第一轮 `scanned=2251, reconciled=2`（正好那两条），第二轮 `scanned=0`。
库存 60 → 67，RECONCILE 流水 7 条，真实孤儿 0。

**新增脚本** `scripts/verify-reconcile.py`（11 项）：造一条孤儿流水 → 对账清掉 → 库存和
流水双向对齐 → 重复触发不加钱 → 拿一笔真订单验证它的流水不被回补。

**负向验证**：把"查询失败"分支改成也推进水位（`handled = false` → `handled = true`），
`InventoryReconcileJobTest` 立刻红 2 个——`should_skip_and_hold_cursor_when_order_service_unknown`
和 `should_advance_cursor_only_to_last_continuous_success`。

动到的文件：
`yichen-api/.../client/OrderInternalClient.java`、
`.../client/OrderInternalClientFallbackFactory.java`（降级返回 `Result.ok(null)` 不是 false）、
`yichen-order-service/.../controller/InternalOrderController.java`、
`.../service/OrderService.java`、`.../service/OrderPersistService.java`、
`yichen-inventory-service/.../service/InventoryService.java`（`reconcileOrphan` +
`findOrphanDeductCandidates`）、`.../job/InventoryReconcileJob.java`、
`.../dto/ReconcileResult.java`、`.../controller/InternalInventoryController.java`、
`.../pom.xml`、`InventoryServiceApplication.java`、
`.../test/.../job/InventoryReconcileJobTest.java`（9 个）、
`scripts/verify-reconcile.py`、`.github/workflows/build.yml`。

**附带修掉了第四十七轮脚本的两个坑**。本轮 CI 第一次跑红在"并发抢购不超卖"（第四十七轮的
步骤，本轮没碰过它），而本地连跑两遍都是 5/5。想查原因时发现拿不到步骤日志（403，需要
仓库 admin），`check-runs` 的 annotations 又是空的——因为 `bad()` 只 `print("[FAIL] ...")`，
没有 `::error::`。**脚本红了但一个字都没留下来**。

两处改动：

- `bad()` 补上 `print("::error::...")`。以后任何一项失败都会出现在 CI 的 annotations 里，
  不用再靠"本地能过 / CI 不能过"地猜。
- 每批并发从 40 压到 25、批间隔 1.3 → 1.4 秒。网关对 order 路由是 50 QPS，40 个一批等于是
  贴着限流线跑，CI 机器慢一点就溢出成 429，而 429 的请求压根没进库存服务——C/D 两项的
  "通过"就是假的。留一半余量，失败的 100 个请求才真的都是库存拒绝。
- 顺手加了基线断言：重置库存后立刻读一次，不是 20 就直接报"A 重置库存"失败，
  以后能一眼分清是"重置没生效"还是"真的超卖"。

本地验证：120 请求 6.6 秒、成功 20、失败 100 全 409。

**还有一个更值得记的坑：CI 红了，但它什么都不说。**

三轮跑红，`check-runs` 里 `output.annotations` 一直是空数组。试过下载步骤日志——403
（要仓库 admin）。试过 `jobs/{id}/logs`——同样 403。所以只能靠"本地能过 / CI 不能过"猜。

真正的数据源是另一个端点：

```
GET /repos/{owner}/{repo}/check-runs/{check_run_id}/annotations
```

`check-runs` 列表里的 `output.annotations` **不会填充**，必须单独调这个。调通之后一眼看到
`扫码量覆盖到这笔订单 {'scanned': 0}`——是断言写错了，不是代码错了。

**E 段为什么在 CI 里必挂**：它下一笔真订单，然后验"这单的 DEDUCT 流水被扫到但不回补"。
可这单的流水是刚刚写的，落在 5 分钟安全窗外，对账压根不该扫它。本地库里躺着 2256 条几天前
的历史流水，所以 `scanned=2249` 看不出来；CI 是全新库，最早的流水才 5.9 分钟，`scanned=0`。

修法：把这条流水的 `create_time` 往前挪到 10 分钟前，再清水位重扫。现在两边都是
`scanned ≥ 1`、`reconciled=0`。

**CI 结果**（run `48920004255`）：单测 42 秒、集成 671 秒、库存对账 4 秒、并发抢购 15 秒、
下游卡住 26 秒，全绿。

**顺带说明**：CI 里对账只跑 4 秒，是因为新库流水少、水位一轮就扫完了。"一轮只扫 500 条
导致尾部孤儿永远轮不到"这个缺陷在 CI 里**照不出来**——它是靠本地 2256 条流水撞出来的。
测试环境干净不等于测试有效。

## 2026-12-12（第四十八轮）：超时不等于失败——库里已经躺着 7 条孤儿流水

order 的 Feign 配了 `read-timeout: 5000`，看着挺规范。这轮想验的是：**下游真的卡住时，
5 秒超时之后会发生什么。**

造"卡住"没用 tc/netem（jre 镜像里没有），直接借 MySQL 行锁：开一个会话
`select ... for update` 锁住 1001 的库存行，对 order 来说这就是"库存服务变慢"。

### 一、第一跑就抓到了

```
下游卡住时的下单：5.0 秒，status=503，message=库存服务暂不可用
[PASS] B 超时生效
[FAIL] D 超时后服务端未提交 — 库存 60→59，DEDUCT 流水 1881→1882
```

**order 侧是对的**：5 秒放弃、回滚、返回 503，没有把线程耗死在 50 秒的
`innodb_lock_wait_timeout` 上。

**inventory 侧是错的**：order 走之后，它还在等那把锁；锁一释放，它把扣减**做完了**，
提交了一条 DEDUCT 流水。于是：

- 库存少 1 件
- 流水多 1 条
- 订单表里没有这个订单号

**超时不等于失败**。对端放弃不代表请求没被执行，这是分布式事务里最经典的脏数据来源。

而且一查历史数据，**库里已经有 7 条这样的孤儿流水**——不是这次测试造出来的，
是之前每次网络抖动/慢查询积累下来的。

### 二、修复：让库存侧比调用方先放弃

根因是两边的时间预算倒挂了：

| 层 | 等待上限 |
|---|---|
| order → inventory（Feign） | 5 秒 |
| inventory 行锁等待（MySQL 默认） | **50 秒** |

调用方 5 秒就走，被调用方还愿意等 50 秒——那 45 秒里它等到的每一个结果，都是**没人要的**。

改法：`yichen-inventory-service/application.yml` 的 Hikari 加一行

```yaml
connection-init-sql: SET SESSION innodb_lock_wait_timeout = 3
```

每个连接建立时把行锁等待压到 3 秒，比 Feign 的 5 秒短。这样锁竞争一旦超过 3 秒，
inventory 自己先失败、事务回滚，order 那边拿到的 500 是"确实没做"，而不是"不知道做没做"。

**3 秒够不够宽**：库存扣减是单行条件更新，正常路径 < 10ms。3 秒意味着 300 倍的余量，
不会误伤正常业务。

### 三、验证

| 场景 | 修复前 | 修复后 |
|---|---|---|
| 下游锁住，下单耗时 | 5.0 秒 | **3.4 秒**（库存先超时） |
| 返回码 | 503 | 503 |
| 订单表 | 未变 | 未变 |
| 库存 | 60 → 59 | **60 不变** |
| DEDUCT 流水 | +1（孤儿） | **不变** |

5/5 通过（`scripts/verify-feign-timeout.py`，约 50 秒，已接进 CI）。

### 四、没做完的

1. **7 条历史孤儿流水还在库里**。清理逻辑不是 DELETE——要按流水回补库存、记一笔
   RECONCILE 流水，还要能重复执行不出错。这本质是"对账补偿任务"，
   和已有的关单补偿、支付对账是同一类东西，单独一轮做。
2. **3 秒只是收窄窗口，不是根治**。如果扣减已经拿到锁、正在提交，而 order 恰好在
   这一刻超时，孤儿流水还是会生成——只是概率从"每次慢查询"降到"极窄的竞态窗口"。
   真正的根治要靠第 1 条的对账任务兜底。

## 2026-12-12（第四十七轮）：并发抢购——第一次跑出来的"通过"是假的

库存扣减用的是条件更新：

```sql
update t_inventory set available = available - #{quantity}, version = version + 1
where product_id = #{productId} and available >= #{quantity} and deleted = 0
```

理论上不会超卖。但"理论对"和"100 个并发打上去真的对"之间差一次实跑，而且这段
代码还有一个容易错位的地方：**流水在扣库存之前写**。

```java
if (!tryRecordFlow(orderNo, item, DEDUCT)) continue;  // 先写流水
deductOne(item);                                       // 再扣库存，失败抛异常回滚
```

如果哪天有人把这两步拆到两个事务，就会出现"有 DEDUCT 流水、库存没减"，对账永远对不上。
所以脚本不但查库存，还要查流水条数。

### 一、第一版脚本"通过"了，但什么都没验到

第一版：库存 50，100 并发同时下单。结果：

```
[PASS] C 不超卖 — 成功 50 / 库存 50，available=0
[PASS] E 失败全是业务拒绝 — 50 个失败，状态码分布 {429: 50}
```

看着全绿，实际上 **50 个失败全是 429 限流**——网关对 order 路由限流 50 QPS，
一半请求根本没进到库存服务。成功 50 只是限流恰好放行了 50 个，跟库存扣减逻辑
一点关系都没有。**这轮如果只看颜色就收工，等于什么都没验。**

### 二、改成能真正打到库存逻辑的造法

- 库存降到 20，让库存先于限流耗尽；
- 120 个请求分 3 批、每批 40 个、批间 1.3 秒，把速率压在 50 QPS 以下；
- E 项断言收紧：失败的必须**全是 409/400**，出现 429 或 503 都判失败。

改完第一次跑又碰上 503（服务刚重启，order→inventory 的 Feign 还没就绪），
同样被新的 E 断言拦下来了——顺手加了 90 秒的就绪等待。

### 三、结果

| 场景 | 结果 |
|---|---|
| 120 请求 × 1 件，库存 20 | 成功 20、失败 100 **全是 409**、`available=0` |
| DEDUCT 流水 | 20 条，与成功订单数一致 |
| 取消全部订单 | 库存回 20，ROLLBACK 流水 20 条 |
| 40 请求 × 2 件，库存 20 | 成功 10（上限 10）、`available=0` |

### 四、负向验证

把条件更新里的 `and available >= #{quantity}` 删掉（`available` 是普通 `INT`，
没有 unsigned 也没有 CHECK，去掉就会真的扣成负数），重建 inventory：

```
[FAIL] C 不超卖 — 成功 40 / 库存 20，available=-20
[FAIL] G 多件并发也不超卖 — 成功 40 上限 10，available=-60
```

恢复后 5/5。这条负向很关键：它证明脚本不是"因为库存够所以永远绿"，
而是真的在盯住那个 `where` 条件。

### 五、这轮没有改业务代码

扣减实现是对的。这轮产出是一个能抓住回归的脚本（`scripts/verify-oversell.py`，5 项，
约 45 秒），已接进 CI。以后再有人"优化"掉条件更新，CI 会红。

## 2026-12-11（第四十六轮）：Redis 一停，缓存变成了单点

看代码时发现的，不用跑就知道：`RedisCacheHelper` 的 `get`/`set`/`delete`/`exists`
全是裸调 `StringRedisTemplate`，没有一处 catch。

redis 进程一停，`RedisConnectionFailureException` 直接抛到 Controller：

| 接口 | 依赖 | 故障表现 |
|---|---|---|
| `GET /api/inventory/{id}` | `cacheHelper.get` | 500 |
| `GET /api/products/{id}` | `cacheHelper.get` | 500 |
| `GET /api/users/{id}` | `cacheHelper.get` | 500 |
| `POST /api/orders` | 扣减后 `delete` + 幂等 `markIfAbsent` | 500 |

**缓存本来是"加速手段"，结果变成了"没有它就不能交易"**——这是最典型的一类可用性事故：
加缓存的时候只想着快，忘了它挂了会怎样。

### 一、两类方法，两种态度

改的时候想清楚一件事：这个 helper 里有两拨语义完全不同的方法，对故障的反应必须相反。

| 类型 | 方法 | Redis 挂了怎么办 | 为什么 |
|---|---|---|---|
| 缓存语义 | `get` `set` `delete` `exists` | **降级**：get 返回 empty、写/删静默、exists 返回 false | 缓存只是快，退化成查库只是慢；抛异常是全站挂 |
| 锁/幂等语义 | `tryLock` `markIfAbsent` | **失败**：抛 `BizException(503)` | 拿不到锁不能假装拿到。返回 true 会重复扣款，返回 false 会误报"重复提交" |

第二类特别容易写错：直觉会想"降级返回 false 也行吧"，但 `acquireIdempotentLock` 拿到
false 会抛 `ORDER_DUPLICATE_SUBMIT`——用户明明第一次下单，却被告知"重复提交"，比 503
更让人困惑，排查也更难。

### 二、改动

只改了一个文件：`yichen-common/yichen-common-cache/.../RedisCacheHelper.java`

- 4 个缓存方法各自包 try-catch，捕获 `RuntimeException` 后按"未命中"处理；
- `tryLock` 捕获后抛 `BizException(SERVICE_UNAVAILABLE, "缓存不可用，无法保证幂等，请稍后重试")`，
  全局异常处理器自动映射 503；
- `unlock` 走静默删除——锁没释放最坏是等 TTL 过期，比中断业务好；
- 告警加了 5 秒节流：Redis 挂掉时每秒几十次调用，不限流会刷爆日志，真正的原因反而被淹掉。

业务代码一行没动：库存、商品、用户三个查询服务自动受益。

### 三、验证

单测 7 个（`RedisCacheHelperTest`，common-cache 之前一个测试都没有）：mock 模板抛
`RedisConnectionFailureException`，逐个别断言"该降级的降级、该抛的抛"。

实跑（`scripts/verify-redis-down.py`，新建，6 项）：

| 场景 | 结果 |
|---|---|
| A 基线：查库存写缓存 | TTL 298 |
| B **Redis 停**：查库存 | **200，available=60 与数据库一致** |
| C Redis 停：查商品详情 | 200 |
| D Redis 停：下单 | **503 "缓存不可用，无法保证幂等"** |
| E Redis 起：缓存重建 | TTL 299 |
| F Redis 起：下单 | 200 |

负向验证：把 `get` 的 try-catch 去掉、只重建 inventory 服务，B 立刻红成
`status=500 返回=None 数据库=59`——和修复前完全一样。恢复后 6/6。

### 四、有意保留的行为

**Redis 不可用时下单失败（503）**，这不是缺陷：

- 下单幂等靠 Redis SETNX，没有它就无法保证"同一请求只下一单"；
- 降级到"不检查幂等"等于把重复扣款的风险交给运气；
- 降级到"数据库唯一索引"需要把幂等键落库、加字段加索引，是另一个量级的改动。

取舍是：**查询可以慢，交易不能错**。如果以后要求下单在 Redis 故障时也可用，
那要走"幂等键入库"的路线，单独一轮做。

## 2026-12-11（第四十五轮）：关单任务每轮只关 50 单

上一轮排查 CI 超时挖出来的：`findTimeoutUnpaid` 是 `orderByAsc(id)` + `limit 50`，
`closeTimeoutOrders()` 只取一批就结束，配合 `fixedDelay 60s`，吞吐上限就是
**3000 单/小时**。

### 一、问题有多大

| 积压 | 旧实现清完需要 | 库存释放延迟 |
|---|---|---|
| 200 单 | 4 轮 / 4 分钟 | 最老的订单等 4 分钟 |
| 2000 单 | 40 轮 / 40 分钟 | 末位订单等 40 分钟 |
| 大促瞬时 2 万单 | 6.7 小时 | 基本上这天别想释放了 |

库存不释放意味着可售库存持续减少——**卖得越多、能卖的越少**，这是自伤。

### 二、为什么不改排序

上一轮我在文档里写"顺带把排序从 id 改成 create_time"，这轮动手时发现不行：
多批扫描要用**游标翻页**（`where id > cursor`），游标必须建在唯一且单调的列上，
`create_time` 会重复（同一毫秒批量下单），得做成 `(create_time, id)` 复合游标，
逻辑复杂度换不来收益——id 自增顺序本来就≈创建顺序，语义是等价的。

真正的问题是"每轮只看一批"，不是"看错了顺序"。

### 三、改法：复用对账任务已经跑熟的写法

`PaymentReconcileJob` 早就是"游标翻页 + 多批 + 时间预算"，关单任务照抄：

```java
private static final int MAX_BATCHES_PER_RUN = 10;      // 500 单/轮
private static final long MAX_DURATION_MILLIS = 20_000L; // 到点就停

long cursor = 0L;
for (int batch = 0; batch < MAX_BATCHES_PER_RUN; batch++) {
    List<OrderEntity> candidates = persistService.findTimeoutUnpaid(deadline, cursor, BATCH_SIZE);
    if (candidates.isEmpty()) break;
    // ...原有单笔处理逻辑不变...
    if (candidates.size() < BATCH_SIZE) break;   // 没满说明后面没了
    cursor = candidates.get(candidates.size() - 1).getId();
    if (System.currentTimeMillis() >= budgetEnd) break;  // 留给下一轮
}
```

`OrderPersistService.findTimeoutUnpaid` 签名加了 `cursor` 参数，查询多一个 `.gt(id, cursor)`。

单笔处理逻辑（查支付 → 已付推进 PAID / 未付关单回补 / 查不到跳过）一行没动，
这是有意的：那块逻辑踩过"已付款订单被关掉"的坑，不在这轮范围里。

### 四、验证

单测 +2（共 11 个）：满批必须继续捞下一批、游标是上一批最后一个 id；未满批必须停，
积压清空后不能每轮多打一次空查。

实跑（`scripts/verify-close-throughput.py`，新建）：

| 积压 | 结果 | 耗时 |
|---|---|---|
| 200 单 | 一轮全部关闭，库存全部回补 | 60 秒（等任务启动） |
| 120 单 | 一轮全部关闭 | **11 秒** |

负向验证：把 `MAX_BATCHES_PER_RUN` 改回 `1`，重建后跑 120 单——`[FAIL] B 一轮内全部关闭
— 只关了 100/120 单，105 秒`（105 秒跨了两轮，每轮 50），库存只补回 100 件。恢复 10 后 3/3。

脚本已接进 CI（`BACKLOG=120`），排在库存缓存之后、热刷新之前——它跑完队列是干净的，
顺带把上一轮"热刷新被积压挤到队尾"的隐患也压掉了。

## 2026-12-11（第四十四轮）：CI 红了一次，账要算到关单队列头上

第四十三轮 push 后 CI 红：run `48770315253` 集成 job 718 秒，挂在最后一步"配置热刷新"。
单测 50 秒绿，缓存步骤本身 20 秒绿，Grafana 35 秒绿——只有热刷新，在同一份代码上前一轮还是绿的。

### 一、排查本身先卡住了

三个通道全断：

| 通道 | 结果 |
|---|---|
| `check-runs` 的 `output.annotations` | 0 条——脚本失败只 `print("✗ ...")`，没打 `::error::` |
| 步骤日志 API | 403，需要 admin 权限 |
| 本机 `gh` CLI | 没装 |

只能从"718 秒里热刷新占 150 秒超时"这个数反推。

### 二、根因在关单查询的排序

`OrderPersistService.findTimeoutUnpaid` 是：

```java
.eq(OrderEntity::getStatus, STATUS_PENDING_PAYMENT)
.lt(OrderEntity::getCreateTime, deadline)
.orderByAsc(OrderEntity::getId)   // 按 id，不是 create_time
.last("limit " + limit)           // BATCH_SIZE = 50
```

`OrderTimeoutCloseJob` 的节奏是 `initial-delay 45s` + `fixedDelay 60s`，**每轮只取 50 单**。
而本轮新加的 `verify-cache.py` 在热刷新之前跑，5 轮 × 15 单造了 75 个未支付订单（CI 用
`CACHE_ROUNDS=3`，约 45 单），加上前面冒烟、抢购、幂等、竞态各用例留下的，队列被排满。

热刷新脚本的逻辑是"把目标订单的 `create_time` 挪到 3 分钟前，等它被关"。目标订单是**最后
创建的，id 最大**，按 `id ASC` 正好排在队尾。150 秒只够跑 2~3 轮、100~150 单，轮不到它。

所以不是热刷新坏了，是**它前面的用例往关单队列里堆了垃圾**。

### 三、修法

| 文件 | 改动 |
|---|---|
| `scripts/verify-cache.py` | E 段收集自己创建的订单号，结束前逐个 `POST /cancel` 取消，新增 H 项断言"清理干净" |
| `scripts/verify-config-refresh.py` | 等待预算 150 → 240 秒；每 30 秒打印一次"队列里比目标更老的待支付订单 N 单"；失败时输出 `::error::` |
| `scripts/verify-config-refresh.py` | 等待循环里查队列深度，下次超时能一眼区分"配置没生效"和"排在队尾" |

缓存脚本清理后库存也回到起点（取消会回补），不再给后续用例留脏数据。

### 四、验证

清理前后同一份代码、同一个脚本：

| | 待支付订单 | 热刷新耗时 | 结果 |
|---|---|---|---|
| 修前 | 75 单积压 | 150 秒超时 | FAIL |
| 修后 | 0 单 | **11 秒** | PASS，队列深度打印 `0 单` |

`verify-cache.py` 变成 8 项，本地 47 秒，H 项输出 `75/75`。

### 五、遗留：关单吞吐本身有问题

`BATCH_SIZE=50` + `fixedDelay 60s` = 3000 单/小时。大促时订单洪水，未支付订单的关闭会持续
落后，库存释放跟着延后。这不是测试问题，是能力问题，下一轮单独处理（每轮循环多批 +
时间预算，参照对账任务的 `MAX_BATCHES_PER_RUN`）。

## 2026-12-11（第四十三轮）：缓存代码写得很讲究，但没验过

`InventoryService` 里那段缓存处理看着像老手写的：

```java
// 缓存失效必须等事务提交后再做。在事务内就删，会出现这个窗口：
// 删缓存 → 另一个读请求 miss 去查库（本事务未提交，读到旧值）→ 把旧值写回缓存 5 分钟 → 本事务提交。
```

注释把 cache-aside 最经典的坑讲清楚了，扣减和回补两条路径都调了 `evictCacheAfterCommit`。
但"讲得清楚"和"真的管用"是两件事，这段一次都没在真实运行里跑过。

### 一、先验基本闭环

| 操作 | 缓存 | 接口 | 数据库 |
| --- | --- | --- | --- |
| 首次查询 | 写入，TTL 299 | 100 | 100 |
| 下单扣 3 | **key 消失** | — | 97 |
| 再查询 | 重新写入 | 97 | 97 |
| 取消订单回补 | **key 消失** | 60 | 60 |

扣减和回补都会删。这条路是通的。

### 二、重点压并发：缓存值会不会挂旧数据

cache-aside 真正的漏洞不在"忘删"，而在顺序：

1. 读请求 miss，去查库，读到 100（此时扣减事务还没提交）
2. 扣减事务提交，删缓存
3. 读请求把 100 写回缓存 ← 挂 5 分钟

窗口只有几百微秒。只能靠压力撞：5 轮 × 8 个读线程持续读 + 连续下 15 单，
一共 **4050 次读、75 次扣减，0 次不一致**。

不是证明"不可能发生"，是证明"在这个负载下没撞到"。这个区别要记住。

### 三、击穿和穿透，量化之后判断不修

- **击穿**：强制 key 1 秒过期，50 并发同时打。打库 **7~10 次**，不是 50 次——
  第一个请求写回缓存后其余就命中了。没有互斥重建，但库存查询是带索引的单行查询，
  这个量级不构成问题。
- **穿透**：查不存在的商品，20 并发打库 **23 次**，且**不缓存空值**。

穿透这条考虑过修（负缓存），最后**决定不修**：接口要 Bearer token，productId 来自商品服务
不是用户输入，扫描成本高；而负缓存会引入新坑——运营刚配好库存，60 秒内仍返回 404。
这个取舍写进了脚本断言：如果哪天改成负缓存，G 段会红，提醒同步更新预期。

### 四、负向验证：把删除注释掉，脚本必须红

把 `afterCommit` 里的 `cacheHelper.delete(key)` 注释掉，重新构建部署：

```
[FAIL] B 扣减后缓存被删 — status=200 key=1
[FAIL] C 扣减后查询等于数据库 — 接口 60 数据库 57
[FAIL] D 回补后缓存被删且值正确 — cancel=200 key=1
[FAIL] E 并发读加扣减后缓存一致 — 1 / 1 轮不一致
```

C 这条就是用户会遇到的现场：**页面显示还有 60 件，数据库只剩 57**。下单不会超卖
（扣减走 DB 条件更新），但会莫名其妙被拒。恢复代码后 7/7。

### 五、数据

| 指标 | 值 |
| --- | --- |
| 脚本 | `scripts/verify-cache.py`，7 项 |
| 本地耗时 | 60 秒（5 轮） |
| CI 耗时 | 约 40 秒（`CACHE_ROUNDS=3`） |
| 并发读次数 | 4050 |
| 一致性不一致次数 | 0 |

缓存只影响"显示对不对"，不影响"能不能卖"——这是这轮验证最想确认的结论，它成立。

## 2026-12-11（第四十二轮）：Grafana 看板没人打开过，429 面板永远是空的

告警验过了，链路验过了，剩下可观测性三件套里的 Grafana 一直没碰：provisioning 文件齐全，
看板 JSON 有 8 个面板，容器一起来就有板，看起来不需要验。

实跑一遍：**provisioning 是好的，7 个面板有数，只有「429 速率」是空的。**

这不是配置错误——那一分钟确实没触发过限流，`rate(...[1m])` 自然没有序列。但它暴露了一个
没人想过的问题：这个面板只在限流发生时才显示东西，而限流发生的时候，也没人会去看它。

### 一、验「能出数」，不是验「配置存在」

新增 `scripts/verify-grafana.py`（11 项，本地 35 秒）：

| 检查 | 内容 |
| --- | --- |
| A | Grafana 健康，数据库 ok（CI 里自己等最多 90 秒） |
| B | provisioning 注入的 datasource 存在且是默认源 |
| C | 看板被加载，面板数量与仓库 JSON 一致 |
| D | 每条查询经「看板自己引用的 uid」代理到 Prometheus 返回成功 |
| E | 6 个稳定指标必须有数据，在线实例数必须等于 7 |
| F | 真触发一次限流，429 面板必须出数 |

D 这项是关键设计：**用看板 JSON 里的 `datasource.uid` 去查，而不是硬编码 `prometheus`**。
uid 对不上是空面板最常见的原因，硬编码会让脚本绕过它、看着通过。

### 二、429 面板：一次 burst 不够，要两个采样点

第一版脚本触发 14 次 429 后等 6 秒就查，面板仍然是空。查 Prometheus 发现数据在：

```
http_server_requests_seconds_count{application="yichen-gateway", status="429"} = 14
```

问题在 `rate(...[1m])`：窗口里至少要两个采样点。14 次请求全落在同一个 15 秒 scrape 间隔内，
只有一个点，rate 无从计算。

改法：burst → 等 16 秒（跨一个 scrape）→ 再 burst → 等 18 秒。窗口里出现两个带增量的样本，
速率才出得来。改完后 28 次限流，面板显示 0.62。

顺手给这个面板加了 `description`：「无数据表示最近窗口内没有触发过限流，这是正常状态，
不是面板故障」。面板应该自己解释自己，不然下一个看它的人还会怀疑它坏了。

### 三、负向验证

把 8 个面板的 `datasource.uid` 全改成 `bogus-uid`，等 35 秒（provisioning 的
`updateIntervalSeconds: 30` 会自动重载），脚本输出 8 条：

```
[FAIL] D 在线实例 查询 — HTTP 404（uid=bogus-uid）
```

恢复后 11/11。这顺带证明了热重载本身是生效的——改文件不用重启 Grafana。

### 四、CI 里补上一直靠巧合起来的东西

启动全栈的命令原来只列了 `prometheus alertmanager`，`zipkin` 是靠 prometheus 的
`depends_on` 顺带拉起来的。链路验证能用，但依赖关系一变就会静默失去对象。

改成显式列出 `zipkin` 和 `grafana`。Grafana 步骤放在告警之后，35 秒。

### 五、数据

| 指标 | 值 |
| --- | --- |
| 面板数 | 8（7 个有数，429 需真限流） |
| 本地耗时 | 35 秒（其中 34 秒在等两个 scrape 点） |
| 在线实例断言 | 7 |

这一轮没有修业务代码——配置本来就是对的。价值在于把"看起来对"变成"真的能出数"，
并且给唯一一个会空着的面板写了说明。

## 2026-12-11（第四十一轮）：一条 trace 都没有，两个 bug 互相掩护

一直以为链路追踪是好的：每个服务的 `application.yml` 都配了采样率 1.0 和 zipkin endpoint，
pom 里也有 `spring-boot-starter-zipkin`，响应头里还带着 `X-Trace-Id`。看着什么都不缺。

实跑一查：`GET /api/v2/services` 返回 `[]`。Zipkin 里一个服务都没有，从项目第一天起就没上报成功过。

### 一、endpoint 属性名在 Boot 4 改了，旧名被静默忽略

各服务写的是 `management.zipkin.tracing.endpoint`。反编译 `ZipkinProperties` 才看到它绑的是
`management.tracing.export.zipkin`：

```
@ConfigurationProperties(value = "management.tracing.export.zipkin")
private String endpoint;   // 默认 http://localhost:9411/api/v2/spans
```

旧名字在 metadata 里还留着（`default=None`），但没有废弃映射注解，绑定器直接不理它。
于是 endpoint 静默回落到默认的 `localhost:9411`——容器里连自己的 9411，当然连不上。

失效症状只有一行 WARN，而且只打首次：

```
Dropped 5 spans due to ConnectException()
All subsequent errors will be logged at FINE level.
```

之后所有上报失败都不再打日志，业务全 200。这就是"配置看起来完整"的典型样子。

改动：7 个服务（gateway / auth / user / product / inventory / order / payment）的
`application.yml`，把 `management.zipkin.tracing.endpoint` 提到
`management.tracing.export.zipkin.endpoint`。

### 二、链路还是断的：`feign-micrometer` 根本不在依赖里

endpoint 修好后 order 能上报了，但一次下单的 trace 里只有 gateway 和 order，inventory 完全没出现。

`dependency:tree` 里 `feign-micrometer` 计数为 0。没有它，Feign 调用不产生 CLIENT span，
也不会把 traceId 放进请求头——下游只能起一条全新的 trace，链路在进程边界断掉。

改动：`yichen-common/yichen-common-openfeign/pom.xml` 加 `io.github.openfeign:feign-micrometer`
（版本由 Spring Cloud BOM 管理）。开关 `spring.cloud.openfeign.micrometer.enabled` 默认就是 true，
不需要额外配置。

### 三、改完 pom 不加 clean，打包是空转的

加完依赖重新打包，镜像里依然没有这个 jar。原因：`maven-jar-plugin` 只比对 `target/classes`
的时间戳，不关心 pom 变没变，判定 up-to-date 就跳过重打包——整个模块构建 0.575 秒，
`BUILD SUCCESS`，但 jar 还是旧的。

而且第一次判断时被自己的写法骗了：`mvn ... | tail -3; echo "pkg=$?"` 拿的是 `tail` 的退出码。

改动：改用 `mvn clean package`，并在验证时直接 `unzip -l target/*.jar | grep feign-micrometer`
确认 jar 内容，而不是只看构建成功。

### 四、验证

新增 `scripts/verify-trace.py`（8 项，本地 1.6 秒）：一次下单后拿响应头的 traceId，去
Zipkin 查这条 trace，断言

| 检查 | 内容 |
| --- | --- |
| A | 响应头带 `X-Trace-Id` |
| B | Zipkin 能查到这条 trace |
| C | gateway / order / inventory / product / payment 五方都在 |
| D | 所有 span 的 traceId 与入口一致 |
| E | 三个下游各有对应路径的 SERVER span |
| F | order 侧至少有 3 个 Feign CLIENT span |

实跑结果：36 个 span，五方服务，order 侧 3 个 CLIENT（`http get` 查商品、`http post` 扣库存、
`http post` 建支付）。

写入时碰到异步上报的时序问题：span 是各服务独立 flush 的，脚本只判"trace 非空"会在 gateway
到达时就返回，把正常链路误判成断链（第一次跑 3/8）。等待条件改成"必需服务到齐"。

负向验证：`docker compose stop zipkin` 后脚本输出
`[FAIL] 0 Zipkin 可达 — 连不上 http://127.0.0.1:9411`，恢复后 8/8。第一版在 Zipkin 连接被拒时
抛未捕获的 `URLError` 直接崩栈，加了前置探测才给得出人话。

已接入 CI，位置在冒烟之后。

## 2026-12-11（第四十轮）：告警规则改坏一个阈值，要等 3 分钟才知道

`verify-alert.sh` 那 13 项一直不在 CI，理由是慢：scrape 15s + `for 1m` + group_wait 10s，
验一次要 3～4 分钟。但"不验"的代价是——告警规则写错了没人知道，而告警本来就是低频的，
错了也不会有人立刻发现。

这轮换个思路：把这条链路拆成两段，快的进 CI，慢的留本地。

### 一、规则表达式用 promtool 测，秒级

Prometheus 自带 `promtool test rules`，可以用模拟序列直接验每条表达式在什么情况下触发，
不用真起服务、不用等时间。`deploy/prometheus/rules_test.yml` 覆盖 5 条规则：

| 规则 | 造的数据 | 断言 |
| --- | --- | --- |
| YichenServiceDown | `up` 从 1 变 0 | 1 分钟内不报（for 未满），2 分钟报 |
| YichenHttp5xxRateHigh | 500 每分钟 100、200 每分钟 900 | 10% > 5% 触发 |
| YichenRateLimited | 429 每分钟 120（2/s） | > 0.5/s 触发 |
| YichenJvmHeapHigh | used 900 / max 1000 | 90% > 85% 触发 |
| 反向断言 | 全部正常值 | 四条都不能触发 |

最后那段反向断言是必须的：没有它，把 `> 0.85` 写成 `< 0.85` 测试照样绿。

**负向验证**：把 5xx 的 `> 0.05` 故意改成 `> -1` 再跑，promtool 报错并被反向断言那段抓住
（`time: 20m, exp:[], got:[...]`）。测试不是空的。

### 二、路由用 Alertmanager API 探，15 秒

规则再对，如果 receiver 地址写错、路由匹配不上，告警还是发不出去。这段不用等 Prometheus：

```
POST /api/v2/alerts  → Alertmanager 分组（group_wait 10s）→ webhook → 本地 sink
```

`scripts/verify-alert-rules.sh` 干这件事，实测 15 秒。

### 三、踩的三个坑

1. **全角标点吃变量**：`$PROBE_NAME，等分组推送` 里的逗号被当成变量名的一部分，
   bash 报 `PROBE_NAME，: unbound variable`。这坑之前记录过，还是又踩了两次，
   现在脚本里凡是紧跟中文的都用 `${VAR}`。
2. **Alertmanager 按 fingerprint 去重**：同一个 alertname + labels 在 `repeat_interval`（1h）
   内只推一次。第二次跑必然收不到，看起来像"路由坏了"。改用带时间戳的 instance 制造新指纹。
3. **端口复用会看错文件**：9099 上残留着上次的 sink（写的是另一个路径），脚本复用它之后
   `grep` 的是自己的新文件，永远为空。现在先 `GET /health`（sink 会回报自己的 `out` 和 `pid`），
   写的地方不一致就报错退出，不硬杀进程——本机杀进程可能被系统权限挡住，CI 是干净环境不会走到这。

### 四、实跑

```
== 1. 规则表达式（promtool 单元测试，模拟序列） ==
  ✓ 5 条规则按预期触发/不触发（含反向断言：正常时不报警）
== 2. 路由：Alertmanager → webhook 接收端 ==
  ✓ 已启动接收端（pid 46861，写 /tmp/yichen-alerts.jsonl）
  ✓ 接收端收到了这条告警（路由 + webhook 地址都通）
结果：5 通过，0 失败      real 0m15.4s
```

连跑两次都过，第二次正确复用同文件接收端。

### 五、还差什么

这套覆盖：指标名/label 拼错、阈值符号写反、receiver 地址错、路由匹配不上。
**没覆盖**：Prometheus 抓不到目标（scrape 配置错、目标没起）。那只能靠 `verify-alert.sh`
端到端跑——它留在本地，需要时再跑。

`alert-sink.py` 的 `/health` 顺手加了 `pid` 字段，冲突时能直接告诉你杀谁。

## 2026-12-11（第三十九轮）：死信队列接了两年，从没真通过一次

上一轮说 `replay-dlt.sh` 这条链路没在真实运行里跑过。这轮去跑，一跑就是两个 bug。

### 一、product 侧根本没有错误处理器

`OrderCreatedListener`（第三十三轮接的销量消费者）注册在 product 服务里，
但 `DefaultErrorHandler` 只写在 order 的 `KafkaConsumerConfiguration` 里。

product 用的是 Spring Boot 自动配置的容器工厂，默认错误处理器是 **重试 9 次后直接跳过**——
消息就这么没了，日志里只有一条 warn。症状是"销量少算了"，不会报错，也没有任何指标会红。

### 二、更糟的：死信 topic 名字是错的

order 里那行看起来没问题：

```java
DeadLetterPublishingRecoverer recoverer = new DeadLetterPublishingRecoverer(kafkaTemplate);
```

但 `DeadLetterPublishingRecoverer` 的**默认后缀是 `-dlt`**，不是 `.DLT`。
所以失败消息实际进的是 `yichen-payment-succeeded-dlt`，而 `replay-dlt.sh` 读的是
`yichen-payment-succeeded.DLT`——读到 0 条，打印「没有待重放的消息」，**退出码 0**。

也就是说：这条链路从来没通过，但每次运行都显示正常。比没做更危险，因为它会让人以为"我们处理过死信了"。

### 三、改法

1. 把错误处理器从 order 挪到 `yichen-common-mq` 的 `MqAutoConfiguration`，
   两个消费者自动都有，`@ConditionalOnMissingBean` 保留服务自己覆盖的余地；
2. 显式指定目标 topic：

```java
new DeadLetterPublishingRecoverer(kafkaTemplate,
        (record, ex) -> new TopicPartition(record.topic() + ".DLT", record.partition()));
```

3. 删掉 `order/config/KafkaConsumerConfiguration.java`（已迁走）。

### 四、测试写成"走一次真实投递"

`MqAutoConfigurationErrorHandlerTest` 没有断言 Bean 存在就完事，而是构造一条消息、
连续调三次 `handleOne`，然后**断言 `kafkaTemplate.send` 收到的 topic 是
`yichen-payment-succeeded.DLT`**。

写这个测试时踩了两下：

- `getBackOff()` 不是公开 API，`recoverer` 字段也不叫这名字——Spring Kafka 把 recoverer
  包成了 `BiFunction`，反射按类型也找不到。最后改成验证行为（真实投一次），反而更靠谱；
- `handleOne` 的签名是 `(Exception, ConsumerRecord, Consumer, MessageListenerContainer)`，
  不是直觉的 `(record, exception, consumer)`。

common-mq 单测 10 → 12，总数 155 → 157。

### 五、实跑

本地 `python3 scripts/verify-dlt.py`，93 秒内四项全过：

```
A. 投一条解析不了的消息，2 秒后出现在 yichen-payment-succeeded.DLT
B. 下单 → 合法事件只放进 DLT（订单仍 PENDING_PAYMENT）
   → 跑 replay-dlt.sh → 订单变 PAID（重放救回成功）
C. 重放后 DLT 里的消息仍在（Kafka 不会因为被消费就删）
D. 投非法消息到 yichen-order-created → 出现在 yichen-order-created.DLT（product 也有死信了）
```

B 段是这个脚本的核心：它验的不是"脚本能跑"，而是**一条真丢了钱的消息能靠重放救回来**。

### 六、接进 CI

放在"商品销量累加"之后。这条链路的失效特征是"脚本显示 PASS 但什么都没发生"，
只有断言"DLT 里必须有这条消息"才能守住。

## 2026-12-11（第三十八轮）：CI 提速的天花板，以及三处"看着像浪费其实是成本"

第三十七轮把竞态脚本从 158 秒压到 31 秒，集成 job 到了 525 秒。这轮继续问：还能省多少？

### 一、先分清剩下的 525 秒

| 类别 | 耗时 | 能不能动 |
| --- | --- | --- |
| 打包 23 + 建镜像 24 + 起栈 45 | 92s | 不能，构建本身 |
| 等待服务健康 | 76s | 只能动轮询粒度 |
| 配置热刷新 | 125s | 不能，真的在等一个 60 秒调度周期 |
| 生产者预热 | 55s | 不能，真的在等 Kafka 恢复 |
| 故障注入（降级 + MQ） | 80s | 部分能 |
| 其余脚本 | 90s | 已无饥饿等待 |

### 二、等待健康那 76 秒是启动串行链，不是轮询慢

业务服务的 healthcheck 是"端口能连即 healthy"，`interval 10s`。76 秒的真实构成是：

```
MySQL/Nacos/Kafka healthy（约 30s）
  → 业务服务 depends_on 才启动，JVM 起完 + 端口开放（约 20s）
  → 每个服务下一次探测命中，最多再滞后 10s
```

轮询间隔从 10 秒收到 5 秒，只省掉最后那一段的滞后（实测约 3～5 秒）。再往下压要改 `healthcheck.interval`，
等于让每个容器每秒自检一次，换 5 秒的收益不划算。

### 三、降级脚本里那 12 秒是重复等待

`scripts/verify-degrade.py` 恢复库存服务后写的是：

```python
if not healthy(INVENTORY_CONTAINER):    # 等容器 healthcheck 变绿，本身十几秒
    ...
else:
    time.sleep(12)                      # 再等熔断器 OPEN 冷却 10 秒
    for i in range(5): ...              # 才开始试探
```

问题在于：**容器恢复的这十几秒，熔断器已经在冷却了**。等它变 healthy 时，10 秒早就过了，
再等 12 秒纯属重复。实测恢复后第 1 次试探就成功。

改成直接试探、被拒就退避重试（3 秒一次，总预算 30 秒），语义反而更贴近真实调用方——
真实流量不会掐着表等冷却，而是不停在试。

本地跑：**61 秒 → 26.7 秒**。

### 四、MQ 故障注入脚本那 15 秒，没动

`scripts/verify-mq-down.py` 恢复 Kafka 后有 `time.sleep(15)  # 给 producer 重新拉元数据`。
理论上可以换成"轮询日志里出现「Kafka 生产者预热成功」"，能省约 10 秒。

没改，因为：

- 日志文案是脚本和代码之间的隐式契约，改文案（哪怕加个词）就会静默失效，脚本还显示 PASS；
- 省 10 秒，换一条"改了文案也不知道坏了"的隐患，不划算。

**能用结构判断的（订单终态、容器健康、topic offset）才适合轮询；靠日志字符串判断的，宁可用固定等待。**

### 五、结论：这条线到头了

能省的是 5～10 秒级，而且是靠改配置或耦合日志文案换来的。剩下的时间都在做真事：

- 配置热刷新的 125 秒 = 一个调度周期，压掉就是弱化断言；
- 生产者的 55 秒 = 真在等 Kafka 恢复 + 退避重试；
- 固定成本 164 秒 = 打包、建镜像、起 15 个容器。

要继续大幅缩短只能拆成两个 job 并行（一个跑核心链路、一个跑故障注入），但每个 job 都要独立起全栈，
**总计算成本翻倍，墙钟时间只减一半**。对个人项目不值。

CI 优化到此为止，下一轮回到功能验证。

## 2026-12-11（第三十七轮）：CI 里 158 秒的脚本，一半时间在空等

用户问「功能开发完要不要做回归测试」，答完顺手把 CI 的耗时翻出来看了一遍，
想判断该不该上 path filter（按改动路径只跑相关脚本）。数据把结论改了。

### 一、先量：636 秒花在哪

集成 job 各步骤实测（run 48707388078）：

| 步骤 | 耗时 | 占比 |
| --- | --- | --- |
| 支付与关单竞态 | 158s | 25% |
| 配置热刷新 | 110s | 17% |
| 等待服务健康 | 76s | 12% |
| 生产者预热 | 59s | 9% |
| 启动全栈 + 打包 + 构建镜像 | 88s | 14% |
| 其余 7 个脚本合计 | 62s | 10% |

固定成本（打包 23 + 建镜像 20 + 起栈 45 + 等健康 76 = 164 秒）占 26%，path filter
一条都省不掉。而两个脚本吃掉 268 秒——**先看脚本为什么慢，比按路径分组更划算**，
而且没有「映射错了悄悄漏测」的风险。

### 二、竞态脚本：`time.sleep(130)`

`scripts/verify-pay-close-race.py` 场景 B 在并发支付回调之后写了：

```python
# 等关单任务至少跑一轮 + Kafka 消费
time.sleep(130)
```

超时关单任务 `interval=60s`，多数时候订单 70 秒内就都到终态了，剩下 60 秒纯空等。
改成轮询：

- 每 3 秒查一次全部订单状态，全部进 `PAID` / `CANCELLED` 就立刻返回；
- 最多等 130 秒（和原来一样），超时后照样走下面的终态断言报错；
- 终态不会再变，所以轮询不可能漏掉中间状态——这不是「用轮询碰运气」，是终态本身的单调性。

### 三、实跑

本地 `time python3 scripts/verify-pay-close-race.py`：**34.5 秒**（原来固定等待就要 142 秒）。

```
场景 A：订单已超时关闭，随后收到支付成功
  已关单，库存 198 -> 199
  12 秒后：订单 CANCELLED，库存 199
  已自动建退款单
场景 B：5 单同时处于超时窗口，支付回调并发打入
  终态分布 {'PAID': 5}，库存 194
  库存守恒：199 - 5 + 0 = 194
[PASS] 支付与关单的终态收口正确（已跑场景：A/B）
```

断言一条没少：关单回补库存、迟到支付不改终态、自动建退款单、库存守恒。

### 四、配置热刷新那 110 秒不动

它已经是 5 秒一次的轮询（`deadline = time.time() + 150`），110 秒里大半是**真的**
在等一个 60 秒的调度周期——改 Nacos 之后必须等关单任务下一轮才会读到新阈值，
这正是它要验证的东西。压掉它等于把断言变弱。

### 五、path filter 的结论

数据上它最多能省脚本那 268 秒的一部分，但省不掉 164 秒固定成本，还要维护
「脚本 ↔ 模块」映射，映射错了会静默漏测。**先不做**，等脚本本身没有明显浪费了再说。

## 2026-12-11（第三十六轮）：预热了，但 Kafka 恢复后没人再试

第三十三轮把销量接上 `ORDER_CREATED` 之后，一直有件事没处理：payment 启动时预热失败的日志。
以前它只是个 warn，现在 event 丢了会变成"销量少算"，值得认真看一遍。

### 一、旧实现的问题：失败即放弃

```java
for (int attempt = 1; attempt <= 3; attempt++) {
    try { kafkaTemplate.partitionsFor(topic); return; }
    catch (RuntimeException ex) { /* sleep 500ms 再试 */ }
}
// 3 次都失败 → warn，然后什么都不做
```

服务比 Kafka 先起来时（`docker compose up -d` 就是这样），这 3 次必然全失败，
producer 一直是冷的。等 Kafka 起来——**没有任何人会再试一次**。

producer 冷着意味着首条 `send()` 要现场建连接、拉元数据，而 `max.block.ms=500`
（为了让 Kafka 挂掉时别拖慢下单）根本不够，于是恢复后的第一笔支付事件依然丢，
订单停在 `PENDING_PAYMENT` 等对账任务 2 分钟后补。

「预热了」和「预热有用」是两件事，旧实现只做到了前一件。

### 二、改法：后台线程退避重试到成功

`DomainEventPublisher.warmUp()` 改成 `warmUpAsync()`：

- `ApplicationRunner` 里调用后立刻返回，**不占启动路径**（以前最长阻塞约 3 秒）；
- 后台 daemon 线程（`yichen-kafka-warmup`）按 500ms → 1s → 2s → 4s → 封顶 10s 退避，
  直到两个 topic 都拿到元数据才退出；
- 首次失败 warn 一次，之后降到 debug——Kafka 长时间不可用时每 10 秒刷一条 warn 会把日志淹掉；
- 成功时打一条 info 带耗时和尝试次数，运维能直接看到 producer 什么时候变热的；
- `@PreDestroy` 中断线程，容器重启不留残线程。

动到的文件：

- `DomainEventPublisher`：`warmUp()` → `warmUpAsync()`，新增退避重试与 `shutdown()`
- `MqAutoConfiguration`：`ApplicationRunner` 改调 `warmUpAsync()`
- `DomainEventPublisherWarmUpTest`：3 → 5 用例（立刻返回 / 一直重试到成功 / 不抛异常 / 只起一个线程）

### 三、实跑：`docker compose stop kafka` 之后重启 payment

```
payment healthy after 15s（Kafka 仍停着）
WARN  Kafka 生产者预热失败，转为后台退避重试（不影响启动，也不影响下单）
docker compose start kafka          → kafka healthy after 7s
INFO  Kafka 生产者预热成功 耗时=46252ms 尝试=9次（期间 Kafka 曾不可用）
```

然后立刻支付一笔：

```
支付前 PAYMENT_SUCCEEDED offset = 16
回调 200   耗时 1.514s
支付后 offset = 17   增量 = 1     ← 事件真的发出去了
事件发送失败日志：0 条
```

对比旧代码的已知行为（第三十轮记录）：重启后第一笔支付必丢，订单 145 秒后才靠对账自愈。

### 四、仍然存在的窗口

预热成功之前发出的消息仍可能丢。退避封顶 10 秒，所以 Kafka 恢复后最坏有约 10 秒的窗口，
这期间正好有支付回调就会丢事件，订单退回对账兜底（延迟 2 分钟）。

要彻底关掉这个窗口只能上 outbox（业务写库和事件同事务落盘，后台补发）。那是另一个量级的改造，
目前的做法是"把窗口从无限缩到 10 秒"，不是"消灭窗口"——这个区别要写清楚，不能宣称不丢。

### 五、接进 CI

新增 `scripts/verify-warmup.py`：停 Kafka → 重建 payment → 断言服务仍能起来 →
起 Kafka → 等后台预热自动恢复 → 支付一笔 → 断言 `PAYMENT_SUCCEEDED` 的 offset 正好 +1。

断言用 **topic offset** 而不是"订单变 PAID"，因为 Kafka 恢复后消费者还有一段 rebalance 空窗
（实测 44 秒），等订单状态会把两个问题混在一起，失败了也分不清是事件丢了还是消费慢了。

---

## 2026-12-11（第三十五轮）：`refreshEnabled=true` 一直是摆设

上一轮查限流时顺手看了一眼 Nacos，发现两件事：配置中心里**一条业务配置都没有**
（`config.import` 全带 `optional:`，空着也能启动），以及 `OrderTimeoutCloseJob` 的超时阈值
是构造器注入的 `final` 字段。当时只是怀疑，这一轮把它验实了。

### 一、现象：日志说刷新成功，行为一点没变

往 Nacos 里发布 `yichen-order-service.yaml`，order 服务的日志立刻响应：

```
[Nacos Config] Receive Nacos config change: dataId=yichen-order-service.yaml, group=YICHEN
[Nacos Config] Load config[dataId=yichen-order-service.yaml, group=YICHEN] success
Refresh keys changed: [yichen.order.timeout-minutes]
```

Environment 确实更新了。然后把 `timeout-minutes` 改成 **0**（意思是所有待支付单下一轮就该被关），
造一单，等 75 秒——订单还是 `PENDING_PAYMENT`，什么都没发生。

改回新代码后再看同一张单：重启后读到 Nacos 的 1 分钟，它被关了。
同一张单，两种表现，把"配置下发通了、业务代码没接住"这件事钉死了。

### 二、根因：两层链路，只通了第一层

| 环节 | 状态 |
|---|---|
| Nacos 变更 → `Environment` | **通**（`Refresh keys changed` 就是证据） |
| `Environment` → 已初始化的 bean 字段 | **断** |

`@Value` 注入到构造器参数后就是个普通字段，Spring Cloud 刷新时只会重建
`@RefreshScope` 的 bean，普通的单例不会被重建，所以字段永远是启动那一刻的值。
这类问题的恶劣之处在于**日志是成功的**——只有去查行为才发现没生效。

### 三、改法：定时任务每轮现读

`OrderTimeoutCloseJob` 把阈值从构造器参数改成每轮 `environment.getProperty(...)`。
定时任务天然每轮都该用最新阈值，现读比挂 `@RefreshScope` 简单，也不会有"刷新时 bean 正好在执行"
导致的半新半旧。

顺手加了一个保护：**阈值 ≤ 0 时回退到默认 15 分钟并打 warn**。0 或负数会让所有待支付订单
在下一轮被立刻关掉，等于把支付入口关了——这种配置错误不该靠人去发现。

动到的文件：

- `OrderTimeoutCloseJob`：构造器参数换成 `Environment`，新增 `resolveTimeoutMinutes()`
- `OrderTimeoutCloseJobTest`：6 → 9 用例（热刷新后下一轮用新值、缺配置用默认、配成 0 回退默认）

### 四、实跑：正向 + 反向

| 步骤 | 结果 |
|---|---|
| 发布 `timeout-minutes: 1`，造单并把 create_time 挪到 3 分钟前 | 34 秒后被关单任务关闭，日志 `超时阈值=1分钟` |
| 改回 `timeout-minutes: 15`，再造一单挪到 3 分钟前 | 订单保持 `PENDING_PAYMENT`（3 < 15，不该关） |

反向验证不能省。只做正向的话，"配置只生效一次"或者"改成 1 之后再也改不回来"这类问题会被漏掉。

顺带确认了：整个过程中 order-service 容器的 `StartedAt` 没变——**没重启**，确实是热刷新。

### 五、已知限制

- `@Scheduled` 的 `initial-delay` / `interval` 仍是启动时解析的，改这两项要重启。
  这是框架层限制，`fixedDelayString` 只支持启动期占位符替换。
- 只有 `OrderTimeoutCloseJob` 改成了现读。其他 `@Value` 字段（如 payment 的回调配置、
  JWT 有效期）仍然是启动时固定——它们要么不该热改，要么改了没有安全边界，暂不动。
- Nacos 里至今没有 `yichen-common.yaml`，公共配置仍然全部来自各服务的 `application.yml`。

### 六、接进 CI

新增 `scripts/verify-config-refresh.py`，在最后（Kafka 故障注入之后）执行：发布 1 分钟阈值 →
造单挪时间 → 最多等 150 秒 → 断言被关单 → **断言容器 `StartedAt` 没变** → 恢复/删除配置。

那条 `StartedAt` 断言是必需的：没有它，"重启后读到新值"也能让脚本通过，
测的就不是热刷新了。

写脚本时踩了两个 Nacos 3.1.1 的坑：v1 的 `GET /nacos/v1/cs/configs` **必须带 `tenant=public`**
（不带读的是空 namespace，一直返回 `config data not exist`，而 POST 却成功）；v2/v3 的配置 API
已经变成 410，提示改用 `/v3/admin/cs/config`。

---

## 2026-12-11（第三十四轮）：限流生效了，但没人知道；失效了，更没人知道

`GatewayRateLimitConfiguration` 里写着三条规则（auth 10、order 50、payment 30 QPS），
README 也把它列在技术栈里。但从写下来到现在，一次都没在真实运行中验证过。

这类东西的特点是**失效没有症状**：规则没匹配上，请求全部 200 通过，
监控曲线更平滑、错误率更低，看着比限流生效时更健康。等到真被刷垮才会发现。

### 一、实测：规则是准的

```
auth 路由 25 并发登录 → 10 个放行、15 个 429
order 路由 70 并发读单 → 恰好 50 个 200、20 个 429
429 响应体：{"code":429,"message":"触发网关限流，请稍后重试","data":null}
```

阈值精确到个位，说明 `RESOURCE_MODE_ROUTE_ID` + 路由 id 的匹配是对的，
`spring.cloud.sentinel.scg.fallback` 的响应体也确实生效了（不是 Sentinel 默认页）。

顺带确认了对正常业务没有误伤：下单实测能力 567 单/分钟 ≈ 9.5 QPS，离 order 的 50 还有 5 倍余量。

### 二、真正的风险在于"没人守"

规则写死在 `@PostConstruct` 里，任何一处改动都会让它静默失效，而且都不会报错：

- 路由 id 从 `yichen-order-service` 改成别的 → 规则名对不上，等于没配；
- Sentinel 网关适配器升级后 `RESOURCE_MODE_ROUTE_ID` 语义变化 → 同上；
- 有人觉得 10 QPS 太紧、直接把规则列表注释掉 → 编译通过、测试通过。

所以新增 `scripts/verify-ratelimit.py`，断言四件事：auth 确实拦、order 确实拦、
429 是统一错误体、**限流窗口过后能正常登录**。最后一条容易被忽略：限流是按秒的令牌桶，
验证脚本自己会把 auth 打满，不收尾的话后面冒烟脚本的第一个登录就撞在 429 上，
现象看起来像鉴权坏了。

脚本已插进 CI，排在冒烟之前。

### 三、已知取舍

- **auth 的 10 QPS 由 login / refresh / logout 共用。** 单实例 10 QPS 对内部系统够用，
  但"多个标签页同时过期、各自刷新"这种场景会撞上。真要放宽，应该把 refresh 拆成独立路由
  单独定阈值，而不是把 10 整体调大——那等于把防爆破的边界也一起放开了。
- **阈值是单实例的。** 生产部署 N 个网关就是 N × 阈值，扩缩容会改变实际防护强度。
- **绕过网关直连 8204 就没有限流。** 这是内网假设，网关是唯一入口。

### 四、环境相关的坑

本地跑脚本时 auth 那波 40 并发会持续几十毫秒，CI runner 慢一些，请求可能跨秒完成，
跨秒越多放行的越多。所以断言留了余量（只要求 429 至少 5 个、放行不超过 30 个），
不做"必须恰好 10 个"这种精确断言——那种断言在共享 runner 上必然 flaky。

---

## 2026-12-11（第三十三轮）：给 ORDER_CREATED 接上第一个消费者

`yichen-order-created` 这个 topic 从建起来就是空转的：order 服务发，没有任何 `@KafkaListener`
收。第三十二轮写完结算状态后回头看它，决定给它一个真正的消费者——**商品销量统计**。

顺手把一个此前没人算过的账算清楚了：这条链路到底丢了多少事件。

### 一、实测：938 单只留下 39 条事件

```
select count(*) from yichen_order.t_order                     -> 938
kafka-get-offsets.sh --topic yichen-order-created --time -1   -> 39
```

这不是消费端丢的（当时根本没有消费者）。是生产端丢的，而且全都有账可查：
第二十二～三十轮的每一个故障注入实验（停 Kafka 验下单、造 120 单积压、验降级）都在
Kafka 停着的状态下真的下过单，下单成功、事件永久丢失。这正是"可用性优先"的代价，
也是为什么销量只能当趋势看、不能当账看。

`t_product` 里 1001 实际卖出 906 件，接入消费者后回放全部 27 条历史事件，销量是 27。
差的那部分不是 bug，是那段 Kafka 挂着的时间。

### 二、实现：三个取舍

| 决定 | 原因 |
|---|---|
| 累加走 `sales_count = sales_count + ?` | 同商品的多个订单事件会被不同线程同时处理，读改写必然丢更新 |
| 幂等用 `eventId` 标记，消费成功后才写 | 与支付事件消费者同一套做法，不引入第二套语义 |
| **不主动清商品详情缓存** | 热商品一有人下单就清缓存等于把缓存废掉；销量允许滞后，靠 10 分钟 TTL 自然更新 |

动到的文件：

- `deploy/sql/01-schema.sql`：`t_product` 加 `sales_count BIGINT NOT NULL DEFAULT 0`
- `ProductEntity` / `ProductResponse`：加 `salesCount`
- `ProductMapper`：新增 `incrementSales(productId, quantity)`，`@Update` 原子累加
- `ProductService.toResponse`：补映射，null 兜底 0
- `yichen-product-service/pom.xml`：加 `yichen-common-mq`
- `OrderCreatedListener`（新建）：消费 `ORDER_CREATED`，group `yichen-product-service`
- product 的 `application.yml`：加 `spring.kafka`，**`listener.auto-startup: false`**
- `OrderCreatedListenerTest`（新建，3 用例）

`auto-startup: false` 不是照抄：第三十一轮踩过的坑在这里会原样复现——容器在 refresh 阶段
构造 consumer，Kafka 主机名解析失败会把整个应用拉垮。所以照样交给 `KafkaConsumerStarter`
在就绪后启动并重试。

**schema 变更要注意**：`sales_count` 写在 `CREATE TABLE IF NOT EXISTS` 里，已经建好的库不会自动加列。
本地库要手工 `ALTER TABLE yichen_product.t_product ADD COLUMN sales_count BIGINT NOT NULL DEFAULT 0`，
或者重建 volume。CI 每次全新起库，不受影响。

### 三、实跑：五个场景

| 场景 | 结果 |
|---|---|
| 下单 1001 x1 + 1002 x2 | 0.25 秒内 1001 +1、1002 +2 |
| 10 并发同商品各 1 件 | 10 单全成功，销量 +10，无丢更新 |
| 重投同一条事件（同 `eventId`） | 销量不动，日志"重复事件，跳过累加" |
| 重启 product | 28 秒 healthy，销量不变，LAG=0（offset 已提交，不重放） |
| Kafka 停着启动 product | 24 秒 healthy（未 Exited），恢复后 10 秒内消费者接上 |

最后一个场景是第三十一轮的回归：product 现在也有 `@KafkaListener` 了，如果有谁把
`auto-startup` 改回默认，这里会立刻红。

### 四、已知代价：详情页销量最多滞后 10 分钟

```
DB:  sales_count = 38
接口（缓存命中）: 28
```

这是刻意选的：宁可滞后，也不要每次下单都去清缓存。运营看到的销量会慢一拍，
但不会因为一个大促把商品详情缓存全部打穿。要做成实时的，就得让销量走单独的短 TTL 缓存，
那是另一个量级的改动。

### 五、接进 CI

新增 `scripts/verify-sales.py`（2 项断言：按件数累加、重投不重复累加），
插在退款链路之后、Kafka 故障注入之前——必须排在停 Kafka 的实验前面。

写这个脚本时踩了一个坑：`kafka-run-class.sh kafka.tools.GetOffsetShell` 在这个镜像里
返回空、退出码却是 0，脚本会把"读不到 offset"当成"topic 为空"而悄悄跳过重复投递的验证。
换成 `kafka-get-offsets.sh` 才拿到真实 offset。

---

## 2026-12-11（第三十二轮）：钱退了，订单还显示"已支付"

原本打算补 `ORDER_CREATED` 的消费者，翻退款链路时发现一个更该先处理的问题：
第二十七轮只校验了"单笔退款 ≤ 支付金额"，从没看过退款成功之后订单是什么状态。

### 一、实测：全额退款 399，订单状态仍是 PAID

```
下单一笔 399.00 → 支付 → 建全额退款 → 等 REFUNDED
查询订单：status=PAID，refund.status=REFUNDED，refund.amount=399.00
```

钱已经退出去了，订单表里没有任何变化。用户打开订单页看到"已支付"，会以为退款没成功。
报表按 `status='PAID'` 统计支付额，也会把这笔算进去。

顺带确认了两件原本担心的事，结果都是好的：

- **重复退款建单被挡住了**。第二次对同一支付单发起全额退款，返回的是**同一个** `refundNo`，
  `t_refund` 上 `uk_order_no` 唯一索引 + `createWithRetry` 的 `DuplicateKeyException` 兜底共同保证。
- **累计不会超退**。既然一单只有一张退款单，累计金额就不可能超过单笔上限。
  代价是**部分退款只能做一次**：先退 100，剩下的 299 再也退不了（幂等直接返回已有单）。
  这是 `RefundService.create` 里写明的取舍，不是缺陷，但要记在文档里。

### 二、改法：不改库，加一个推导出来的结算状态

真正的修法应该是"退款成功后把订单置为 REFUNDED"，但退款在 payment 服务、订单在 order 服务，
跨服务写状态要引入新的失败模式（调用失败谁补、事件丢了怎么办），风险和收益不匹配。

改为在订单视图里加 `settlementStatus`，由 `status` 与实时查到的 `refund` 推导：

| 订单 `status` | 退款单 | `settlementStatus` |
|---|---|---|
| PENDING_PAYMENT | 无 | UNPAID |
| PAID | 无 / REFUNDING / FAILED | PAID |
| PAID | REFUNDED，金额 = 订单金额 | **REFUNDED** |
| PAID | REFUNDED，金额 < 订单金额 | **PARTIALLY_REFUNDED** |
| CANCELLED | 无 | CLOSED |
| CANCELLED | REFUNDED | REFUNDED |

只认 `REFUNDED`：退款单停在 `REFUNDING` 说明钱还没出去，不能提前说"已退款"；`FAILED` 已转人工，同理。

**动到的文件**：`order/dto/OrderResponse.java`（加字段）、`order/service/OrderService.java`
（`settlementStatusOf`），`OrderServiceRefundViewTest` 加 4 个用例。

已知限制：列表接口不查退款（避免每单一次远程调用），所以列表里的 `settlementStatus` 不含退款信息，
仍是 PAID。要看准确结算状态得进详情。这条写进了 `docs/architecture.md`。

### 三、实测

| 场景 | `status` | `settlementStatus` |
|---|---|---|
| 只支付 | PAID | PAID |
| 部分退款 100（订单 399） | PAID | PARTIALLY_REFUNDED |
| 全额退款 399 | PAID | REFUNDED |

改造前第一种和第三种在接口上完全一样。

### 验证

- 单测：order 36 → 40，全仓库 **143 → 147**，`mvn verify` 通过。
- 三种场景都是真实下单 + 真实支付回调 + 真实退款执行，退款走 `RefundRetryJob` 的 60 秒周期。
- `scripts/smoke.py` 只断言 `status`，新增字段向后兼容，不影响既有用例。

---

## 2026-12-11（第三十一轮）：MQ 不可用时服务起不来，改造过程中又踩到一个假成功

上一轮验对账时用 `--no-deps` 单独重建 order-service，容器直接 `Exited (1)`。
这轮把它修掉，结果第一版改法在实测中失效——`start()` 不抛异常不等于起来了。

### 一、问题：消费者把整个应用拖下水

```
ConfigException: No resolvable bootstrap urls given in bootstrap.servers
  at KafkaMessageListenerContainer$ListenerConsumer.<init>
  at KafkaListenerEndpointRegistry.startIfNecessary
  at DefaultLifecycleProcessor.doStart
```

`@KafkaListener` 的容器随 `SmartLifecycle` 在上下文 refresh 阶段启动，consumer 构造时就要解析
`bootstrap.servers`。Kafka 容器不存在 → 主机名无法解析 → 抛异常 → 应用退出。
payment 只有懒加载的 producer，所以第二十九轮"Kafka 停着启动 payment"能过；order 有消费者，过不了。

影响面：消费只是异步旁路，下单支付主线不经过 MQ，却因为 broker 不在而整体不可用。

### 二、改法：关掉自动启动，就绪后自己起、失败重试

- `yichen-common/yichen-common-mq/.../config/KafkaConsumerStarter.java`（新建）：
  监听 `ApplicationReadyEvent`，逐个 `container.start()`；失败不抛、每 10 秒重试，成功后停掉重试线程。
- `MqAutoConfiguration.java`：注册该 bean（无监听容器时是空操作）。
- order-service `application.yml`：`spring.kafka.listener.auto-startup: false`。

用 `container.start()` 而不是 `registry.start()`，因为后者在部分版本会跳过 `autoStartup=false` 的容器，
正好是这里要启动的那批。

### 三、实测踩坑：`start()` 不抛异常，不代表消费者起来了

第一版只按"start() 是否抛异常"判定成功。实测日志：

```
08:54:48 WARN  启动失败 成功=0/1 原因=Failed to construct kafka consumer
08:54:58 INFO  已启动 trigger=定时重试 容器数=1     ← Kafka 还停着
```

第二次 `start()` 静默返回，代码据此判定成功并关掉重试线程——**消费者从此永久失联，
Kafka 恢复也不会接上**。这比原来的"起不来"更隐蔽：应用 healthy、下单正常，只是再也收不到事件。

改法：`start()` 之后再查 `container.isRunning()`，没进入运行态也算失败；抛异常时先 `stop()` 清理
半初始化状态再等下一轮。单测补了 `should_report_failure_when_container_started_but_not_running`。

### 四、最终验证

| 步骤 | 结果 |
|---|---|
| Kafka 停着，`up -d --no-deps order-service` | **healthy 50 秒**（改造前 `Exited (1)`） |
| 消费者首启 | 正确报失败并重试，没有假成功 |
| `compose start kafka` | 10 秒内日志出现 `已启动 trigger=定时重试` |
| 下单 + 支付回调 | 下单 0.535s、回调 0.295s、订单 **0.68 秒**变 `PAID` |

另外量到两个副作用，都不是缺陷但要记下来：

- **rebalance 有 44 秒空窗**。服务重启后新 consumer 07:58:57 开始 `(Re-)joining group`，
  08:59:41 才 `Successfully joined`，正好等旧成员的 `session.timeout.ms`（默认 45 秒）过期。
  这期间的支付事件不丢，offset 还在，只是延迟消费。
- **容器日志会累积**。`docker compose stop` 不删容器，再次 `up` 复用同一个容器，`docker logs`
  会连着上一次运行的日志。我一度被 08:53:44 那条"启动成功"误导，以为是同一进程里成功了又失败。
  排查这类问题先看 `docker inspect` 的 `Created` / `StartedAt`，或者 `docker compose down` 后重来。
- 顺带看到 payment 启动时 `Kafka 生产者预热失败 topic=yichen-order-created`：全栈刚起来时
  Kafka 虽已 healthy，元数据请求尚不可用，预热 3×500ms 窗口不够。第一笔 `ORDER_CREATED` 会丢，
  该 topic 目前没有消费者，先不动；接消费者时需要一起处理。

### 验证

- 单测：common-mq 3 → 8（新增 `KafkaConsumerStarterTest` 5 个用例），全仓库 **138 → 143**，`mvn verify` 通过。
- 四组实测见上表，全部在 Kafka 真实停止/启动的容器环境里完成。

---

## 2026-12-10（第三十轮）：对账吞吐被 50 单/分钟锁死，以及一个更严重的意外发现

这轮本来只想量一下 `PaymentReconcileJob` 的 `BATCH_SIZE=50` 是不是真瓶颈，结果是瓶颈，
而且量出了一个比原始问题更严重的缺陷（见第四节，未修，留给下一轮）。

### 一、原始设计能跑通，但吞吐严重不匹配

停 Kafka，用 10 并发下单+支付造 120 单积压（下单 12.7 秒完成，回调全部 200、事件全部丢失），
然后盯 `PENDING_PAYMENT → PAID` 的曲线：

| 时刻 | 对账日志 | 累计补齐 |
|---|---|---|
| 19:22:16 | `扫描=20 补齐=20` | 20 |
| 19:23:17 | `扫描=50 补齐=50` | 70 |
| 19:24:17 | `扫描=50 补齐=50` | 120 |

三轮、间隔精确 60 秒、4 分钟补完，无订单被误关（`CANCELLED=0`）。第一轮只补 20 是因为
120 单实际创建于 19:20:14~19:20:25（跨 11 秒），2 分钟门槛卡在 19:20:16，只放过最早那 20 单——
这里特意核对了 `min/max(create_time)` 和两个容器的 `date`，确认不是时钟偏差。

关键数据是单轮耗时：**50 单只要 0.3~0.7 秒**。也就是 60 秒周期里 59 秒是空闲，
吞吐却被 `BATCH_SIZE` 硬卡在 50 单/分钟，而实测下单能力是 **567 单/分钟**。
差了 11 倍：Kafka 挂 5 分钟积压约 2800 单，按原设计要补 56 分钟，而 15 分钟关单线早就到了。
（关单任务会先查支付状态、已付则 `markPaid`，所以不会真丢钱，但用户要盯着"待支付"最长 15 分钟。）

### 二、改法：单次执行内连续补多批

调大 `BATCH_SIZE` 不够——它只改变单批大小，不改变"一轮只跑一次"的结构。改为在
`reconcilePaymentStatus()` 内部循环，直到捞不满一批或超出预算：

- `MAX_BATCHES_PER_RUN = 10`（单轮最多 500 单）
- `MAX_DURATION_MILLIS = 20_000`（时间预算，防止 Feign 变慢时长时间占用 `scheduling-1`）
- 翻页用 **id 递增游标**（`gt(id, cursor)`），不是重复 `limit 50`。原因是后者在积压里混着
  "真没付"的订单时会一直捞到同一批，补不动还占满批次；游标保证一轮内不重复扫。
  雪花 ID 由单实例生成、单调递增，可当游标；主键异常时直接结束本轮而不是空转。

**动到的文件**：`yichen-services/yichen-order-service/.../job/PaymentReconcileJob.java`
（拆出 `fetchBatch(cursor)` / `reconcile(candidates)`），
`PaymentReconcileJobTest.java` 加 `should_continue_into_next_batch_when_current_batch_is_full`、
`should_stop_at_max_batches_even_if_backlog_remains` 两个用例（原 3 个用例补 `setId`）。

### 三、改造后实测：120 单从 3 轮压到 1 轮

同样条件再造 120 单（10.3 秒完成，Kafka 仍停）：

```
19:36:16  PENDING=120
19:36:37  PENDING=0          ← 一次跳完
对账补偿完成 扫描=120 补齐=120
```

单轮耗时 **1.32 秒**（19:36:30.395 → 19:36:31.718，3 批）。端到端从下单到全部 `PAID`
用了 2 分 3 秒，其中 2 分钟是 `MIN_AGE_MINUTES` 门槛，已经到理论最快。

| | 改造前 | 改造后 |
|---|---|---|
| 120 单补齐 | 3 轮 / 4 分钟 | 1 轮 / 1.32 秒 |
| 吞吐上限 | 50 单/分钟 | 500 单/轮（实测 120 单只占 1.3 秒） |

### 四、意外发现：Kafka 容器不存在时 order-service 起不来（未修，下轮处理）

为了省时间用 `docker compose up -d --no-deps order-service` 重建容器（Kafka 当时停着），
容器 `Exited (1)`。日志：

```
Caused by: org.apache.kafka.common.config.ConfigException:
    No resolvable bootstrap urls given in bootstrap.servers
  at KafkaMessageListenerContainer$ListenerConsumer.<init>
  at KafkaListenerEndpointRegistry.start
```

原因：`@KafkaListener` 的 consumer 在 **Spring 上下文启动阶段**就创建并解析 `kafka:9092`，
容器不存在导致主机名无法解析，直接抛异常把整个 context 拉垮。
payment 只有懒加载的 producer，所以第二十九轮"Kafka 停着启动 payment"能过；order 有消费者，过不了。

影响面比第二十三轮那个"Kafka 挂了不影响下单"更大：那条验的是 Kafka 已启动后挂掉，
而这条是 **order-service 自己重启时 Kafka 不在，它压根起不来，整条交易链路不可用**。
compose 里 `depends_on.kafka: service_healthy` 挡住了正常路径，但挡不住
Kafka 被 OOM 杀掉后无人重启、K8s 下 Kafka 未就绪、运维单独重启单个服务这几种情况。

本轮不修，原因是它属于另一处独立改动（消费者延迟启动 + 失败不阻断 + 后续自动重连），
按"一次只做一个组件"留到下一轮，避免和对账改造混在一个提交里说不清。

### 验证

- 单测：`PaymentReconcileJobTest` 3 → 5，全仓库 **136 → 138**，`mvn verify` 通过。
- 改造前：120 单 / 3 轮 / 4 分钟；改造后：120 单 / 1 轮 / 1.32 秒。两次都是 Kafka 全程停止，
  证明对账不依赖 MQ。
- 无订单被误关（两次实验 `CANCELLED` 均为 0），库存前后一致（1001 由 199 消耗后手工重置）。

---

## 2026-12-10（第二十九轮）：服务重启后的第一笔支付，事件必丢

这轮三个目的：验证上一轮那个 try-catch 的兜底是否真存在、给容器补上资源和就绪约束、
以及顺着冒烟的一次失败挖出一个冷启动缺陷。

### 一、对账兜底验证过了：145 秒补上，不依赖 MQ

第二十七轮给 `publishSucceeded` 加 try-catch 时说"事件丢了由订单侧对账任务兜底"，
但那个兜底从来没在真实运行中验过——如果它不存在，那次修复就是把 500 换成了静默丢单。

做法：下单 → 停 Kafka → 打支付回调 → 确认事件丢失（回调 200，订单仍 `PENDING_PAYMENT`）
→ **Kafka 全程不重启**，盯订单状态。

结果 145 秒后订单自己变成 `PAID`。原因是 `PaymentReconcileJob` 走的是 HTTP 直连 payment
（`yichen.reconcile.payment.interval: 60s`、`initial-delay: 30s`，只捞 2 分钟前的 `PENDING_PAYMENT`），
跟 Kafka 没关系。所以 MQ 挂了也不影响兜底，而且最慢 3 分钟就能补上，远早于 15 分钟关单。

结论：第二十七轮那次修复的前提成立。

### 二、容器补了内存上限和 Kafka healthcheck

上一轮 `order-service` / `nacos` 双双被 OOM 杀掉（退出码 137），根因是没有单容器上限，
一个容器涨内存会把整台机器拖垮。

- 7 个业务服务 `mem_limit: 576m`（JVM 是 `-Xmx320m`，非堆约 150m）
- kafka 640m、nacos 768m、mysql 512m、redis 192m
- Kafka 补上 healthcheck：`kafka-broker-api-versions.sh --bootstrap-server localhost:9092`，
  业务服务的 `depends_on.kafka` 从 `service_started` 改成 `service_healthy`

用 API 版本查询而不是端口探测，是因为端口通不代表 broker 能接请求——这一点在下面第三节
被反向证实了：healthcheck 通过之后，第一笔消息照样可能因为元数据没就绪发失败。

加上限之后全栈起来，实际占用：nacos 659/768、kafka 548/640、gateway 433/576、
mysql 427/512、order 385/576，都在线内。

### 三、缺陷：每次重启后的第一笔支付，成功事件必丢

改完 compose 后本地冒烟 26 项里挂了 2 项：「支付后订单变 PAID（3 秒内）」和连带的
「已支付订单不可取消」。再跑一次又全过，说明不是稳定失败，于是单独做了对照实验。

实验：Kafka 保持运行，只 `docker compose restart payment-service`，等 healthy 后立刻打一笔支付。

| 轮次 | 回调 | 订单变 PAID | 事件发送失败日志 |
| --- | --- | --- | --- |
| 修复前 | 200 | 否 | **1** |
| 修复后 | 200 | 是（1 秒内） | 0 |

根因：`KafkaTemplate` 是懒初始化的，producer 在**第一笔业务消息**时才创建并拉元数据。
而 `max.block.ms` 第二十三轮为了「Kafka 挂掉时别拖慢下单」调成了 500ms——
首次拉元数据经常超过这个时间，于是重启后的第一笔 `send()` 直接抛
`Topic ... not present in metadata after 500 ms`。

后果：支付单已经是 `PAID`，事件丢了，订单停在 `PENDING_PAYMENT`，用户看到"付了钱但订单待支付"，
2 分钟后被对账补上。功能上能自愈，但每次发布都会触发一次，属于必须修掉的体验缺陷。

### 修法：启动时预热生产者

`DomainEventPublisher` 加 `warmUp()`，在 `MqAutoConfiguration` 里用 `ApplicationRunner`
在启动完成时调用，对两个已知 topic 各做一次 `partitionsFor`，把元数据拉取的开销挪到启动期。

第一次预热一定会超时（producer 刚创建，请求还在路上），所以加了 3 次重试、间隔 500ms。
这个数字是实测出来的：只做一次的话预热失败、首单却成功了——因为那次失败的调用
顺带把后台的元数据拉取启动了。与其依赖这种副作用，不如显式重试到成功。

预热失败不阻断启动：Kafka 本来就没起时会 warn 两条，应用照常起来。
实测 Kafka 停着启动 payment：20 秒 healthy、登录 200、两条预热 warn。

### 动到的文件

- `deploy/docker-compose.yml`：7 个业务服务 + 4 个中间件的 `mem_limit`；Kafka healthcheck；
  `depends_on.kafka` 改 `service_healthy`
- `yichen-common/yichen-common-mq/src/main/java/com/yichen/common/mq/publisher/DomainEventPublisher.java`：
  新增 `warmUp()` / `warmUpTopic()`
- `yichen-common/yichen-common-mq/src/main/java/com/yichen/common/mq/config/MqAutoConfiguration.java`：
  注册 `ApplicationRunner` 触发预热
- `yichen-common/yichen-common-mq/pom.xml`：加 `spring-boot-starter-test`
- `yichen-common/yichen-common-mq/src/test/java/com/yichen/common/mq/publisher/DomainEventPublisherWarmUpTest.java`（新建）：3 个用例
- `docs/TESTING.md`、`README.md`：同步

### 验证

单测 common-mq 0 → **3**，全仓库 **136**。

| 场景 | 结果 |
| --- | --- |
| Kafka 正常，重启 payment 后首单 | 2 轮实验：回调 200、订单 1 秒内 PAID、事件失败 0 次 |
| Kafka 停着启动 payment | 20 秒 healthy、预热 warn 2 条、业务可用 |
| 事件丢失后对账兜底 | 145 秒补成 PAID，Kafka 全程没起 |
| 全栈 healthy | 11/11，Kafka 首次显示 `(healthy)` |

---

## 2026-12-10（第二十八轮）：同一张退款单并发执行，退了 10 次

上一轮补了退款金额的上限，这轮继续往执行环节看。结论比金额那条更严重。

### 缺陷：execute 没有抢占，并发进来一个线程调一次渠道

`RefundService.execute` 的顺序是「读单 → 判状态 → 调 `refundGateway.refund()` → 写回」。
读和写之间没有任何互斥，而 `RefundRetryJob` 是独立调度线程、`mock-refund` 是 HTTP 线程，
两者完全可以同时进入。

实测：建一张 399.00 的退款单，然后 20 个线程同时调 `POST /internal/refunds/{refundNo}/mock-refund`：

| 指标 | 修复前 | 修复后 |
| --- | --- | --- |
| HTTP 返回 | 20 个 200 | 20 个 200 |
| 日志「渠道退款成功」 | **10 条** | **1 条** |
| 日志「退款完成」 | 10 条 | 1 条 |
| 数据库 | 一条单，`REFUNDED` | 一条单，`REFUNDED` |

数据库完全看不出问题——只有一条退款单、状态正常、金额正确。**钱多退了 9 份。**
这类缺陷单看接口返回和数据状态都验不出来，只能数渠道调用次数。

为什么是 10 而不是 20：先到的线程把它推到 `REFUNDED` 之后，后到的读到终态就提前返回了。
竞态窗口内正好挤进去 10 个。

### 修法：执行租约

`t_refund` 加一列 `executing_until`，调渠道之前先抢：

```
UPDATE t_refund
   SET executing_until = now + 60s
 WHERE refund_no = ?
   AND status IN ('REQUIRED', 'REFUNDING')
   AND (executing_until IS NULL OR executing_until < now)
```

一条 UPDATE 同时判定「状态未终态」和「租约为空或已过期」，`affected=1` 的那个线程才继续。
其余线程直接返回当前状态，HTTP 仍是 200（幂等语义，调用方不用区分"我抢到了"和"别人在跑"）。

选租约而不是别的方案的原因：

- **不用 `version` 列做 CAS**：抢占后 version 变了，之后才读到数据的线程会以为自己是新的抢占者，挡不住
- **不用 `SELECT ... FOR UPDATE` 包住整个执行**：渠道调用是远程 IO，长事务占连接，是明确的反模式
- **不把 `REFUNDING` 当"执行中"**：它是失败后待重试的状态，混用会让重试走不通

租约 60 秒到期，进程半路挂掉也不会把这张单永久卡死；`markRefunded` / `recordFailure`
执行完都会把 `executing_until` 清空。**没有清空的话失败重试会被堵 60 秒**，这条也验了（见下）。

### 顺带：markRefunded 的返回值之前没人看

`markRefunded` 是条件更新、返回 boolean，但 `execute` 里忽略了返回值，
不管更新成功与否都打「退款完成」。现在改成按返回值分别打 info / warn。

### 动到的文件

- `deploy/sql/01-schema.sql`：`t_refund` 加 `executing_until`
- `yichen-services/yichen-payment-service/src/main/java/com/yichen/payment/entity/RefundEntity.java`：加字段
- `yichen-services/yichen-payment-service/src/main/java/com/yichen/payment/service/RefundPersistService.java`：
  新增 `tryAcquireExecution`；`markRefunded` / `recordFailure` 执行完释放租约
- `yichen-services/yichen-payment-service/src/main/java/com/yichen/payment/service/RefundService.java`：
  `execute` 先抢租约；`markRefunded` 返回值用于区分日志
- `yichen-services/yichen-payment-service/src/test/java/com/yichen/payment/service/RefundServiceTest.java`：
  加 `executeSkipsChannelWhenLeaseNotAcquired`，并给既有用例默认放行租约
- `deploy/docker-compose.yml`：payment 暴露 `YICHEN_REFUND_MOCK_FAIL_TIMES` / `YICHEN_REFUND_RETRY_INTERVAL`
- `scripts/verify-refund.py`：新增第 5 组并发场景，读容器日志数渠道调用次数
- `docs/TESTING.md`、`README.md`：同步

### 验证

单测 payment 48 → **49**，全仓库 **133**。`verify-refund.py` 6 组 16 项本地全过。

并发 20 线程后：渠道 1 次、19 条「正在被其他线程执行」日志、退款单 `REFUNDED`。

失败重试链单独验了一次（`YICHEN_REFUND_MOCK_FAIL_TIMES=2`、`YICHEN_REFUND_RETRY_INTERVAL=10s`）：

| 时间 | 状态 | attempts |
| --- | --- | --- |
| 首次执行 | REFUNDING | 1 |
| +10s | REFUNDING | 2 |
| +15s | REFUNDED | 2 |

说明租约在失败后被正确释放，没有把重试堵死。

### CI 红了一次：脚本的日志时序假设

这轮推上去 CI 在「消息中间件故障注入」那步失败，退款步骤本身是过的。本地复跑同一个脚本却通过，
说明是用例自身不稳。

原因：`verify-mq-down.py` 停掉 Kafka、下完 5 单，就立刻去数 order 侧的「事件发送失败」日志。
但 `send()` 是异步的，失败回调要等 `delivery.timeout.ms`（5 秒）之后才打日志。
本地机器下单慢，5 单跑完日志已经出来了；CI 机器快，下单 3 秒就结束，查日志时一条都没有，
于是判成「异常被吞」，报失败。

修法：把「查一次」改成「最多等 20 秒，每秒查一次」，拿到第一条就停。
顺便把 `--since` 的起点从"停止时刻 + 5 秒"改回"停止时刻"——多加的 5 秒本身就是拿时序凑的。

这属于脚本缺陷，不是业务缺陷：业务上「Kafka 挂了下单照常成功」这件事一直是成立的。

### 环境上的一个插曲

排查时发现 `order-service` 和 `nacos` 都 `Exited (137)`：Docker Desktop 的 7.7G 内存被 14 个容器
（外加另一个项目）撑爆，内核按 OOM 顺序杀。Kafka 上一轮也是这么没的。
本地验证时停掉 prometheus / grafana / zipkin / alertmanager 释放了约 1G，业务服务全部正常。
compose 给 Kafka 加内存上限、给业务容器加 `mem_limit` 这件事留到后面单独做。

---

## 2026-12-10（第二十七轮）：退款能退超支付金额，而且真的退出去过

这轮验退款链路，验出两个缺陷，其中一个已经造成了实际资金损失。

### 缺陷一：退款金额没有上限，399 的支付单退 499 也照建

`RefundService.create` 只校验三件事：支付单存在、状态是 PAID、`orderNo` 和 `paymentNo` 对得上。
**`request.amount()` 一次都没被比较过**。金额下限（>0）由 `@Valid` 上的 `@DecimalMin` 挡住，
上限是空的。

实测（修复前）：

| 请求 | 结果 |
| --- | --- |
| 对 399.00 的支付单退 499.00 | **200，建出退款单** |
| 退 0 / 退 -5 | 400，被参数校验拦住 |

更关键的是**这张超退单后来真的被退掉了**：`RefundRetryJob` 每 60 秒扫一次 `REQUIRED`，
把 499 元的退款单推进到 `REFUNDED`，`MockRefundGateway` 记了"渠道退款成功"。
也就是说这不是理论风险——不拦的话钱就是会出去。

### 修法一

在 `RefundService.create` 里加一道上界校验：`request.amount() > payment.getAmount()` 直接抛
`REFUND_STATUS_INVALID`，消息里带上两边金额。下限不动（`@Valid` 已覆盖）。

允许 `amount < 支付金额` 的部分退款：退款单按 `order_no` 唯一，同一订单最多一张退款单，
不存在"多次部分退款累加超退"。

### 缺陷二：Kafka 一挂，支付回调直接 500

排查上面那单的支付回调时，回调返回了 500。日志里是 `java.net.UnknownHostException: kafka`，
再查容器，`yichen-cloud-kafka-1` **24 分钟前就因为 OOM 被 SIGKILL 了**（退出码 137）。

根因：`PaymentService.publishSucceeded` 直接调 `eventPublisher.publish`，外面没有 try-catch。
Kafka 不可用时 producer 抛 `TimeoutException`，一路冒到 `GlobalExceptionHandler`，回调变成 500。
而订单侧的 `publishOrderCreated` 一直是有 try-catch 的——两边不一致，是漏写不是设计。

这件事的后果：渠道收到 500 会认为回调没送达，不断重试。而支付单其实已经是 PAID 了，
每次重试都幂等返回，等于白挨一轮又一轮的无效请求。

### 修法二

给 `publishSucceeded` 套上 try-catch，失败只 `log.error`。支付单在发事件之前就已经提交成 PAID，
事件发不出去不代表这笔支付没成功；事件丢了由订单侧的 `PaymentReconcileJob` 对账兜底。

对照实测（停掉 Kafka）：

| 版本 | 支付回调 |
| --- | --- |
| 修复前 | **500** |
| 修复后 | 200，0.55s（≈ `max.block.ms` 500ms + 开销） |

两次连续回调都是 200，日志里两条"支付成功事件发送失败"，支付单状态仍是 PAID。

### 动到的文件

- `yichen-services/yichen-payment-service/src/main/java/com/yichen/payment/service/RefundService.java`：
  `create` 加金额上界校验
- `yichen-services/yichen-payment-service/src/main/java/com/yichen/payment/service/PaymentService.java`：
  `publishSucceeded` 加 try-catch
- `yichen-services/yichen-payment-service/src/test/java/com/yichen/payment/service/RefundServiceTest.java`：
  加 `createRejectsAmountOverPayment`、`createAllowsPartialRefundBelowPaymentAmount`
- `yichen-services/yichen-payment-service/src/test/java/com/yichen/payment/service/PaymentChannelPaidTest.java`：
  加 `keepsCallbackSuccessfulWhenEventPublishFails`
- `scripts/verify-refund.py`（新建）：5 组场景 13 项断言
- `.github/workflows/build.yml`：集成 job 新增退款步骤
- `docs/TESTING.md`、`README.md`：同步

### 验证

单测 payment 45 → **48**，全仓库 **132**。脚本 `verify-refund.py` 本地 13/13 通过：

| 场景 | 断言 |
| --- | --- |
| 超退 100 元 | 409，且订单下没有生成退款单 |
| 全额退款 | 200 → REQUIRED → 手动执行 → REFUNDED |
| 同单重复建 | 200 且复用同一 refundNo |
| 部分退款 0.01 | 200 → REFUNDED，金额没被放大 |
| 金额 0 / -5 | 400 |

---

## 2026-12-10（第二十六轮）：幂等锁的加锁顺序错了，修掉

这轮本来只打算"验证幂等"，结果验出了一个真缺陷。

### 缺陷：一次参数错误能把 key 锁死 10 分钟

`OrderService.create` 原来的顺序是：

```
userId → acquireIdempotentLock(key) → mergeItems(items) → try { ... } catch { releaseLock }
```

`mergeItems` 会抛异常（同一商品多行合并后超过 999 件），而它在 `try` **外面**。
后果是：锁已经加上了，异常直接往上抛，**没有任何代码去释放这个 key**，
要等 10 分钟的 TTL 自然过期。

实测（修复前）：

| 步骤 | 结果 |
| --- | --- |
| 两行同商品各 600 件（合并 1200 超限） | 400「单个商品最多购买 999 件」 |
| 同一个 key 再下一单正常商品 | **409 4003「订单重复提交」** |

用户在提交时填错数量、改对再提交——如果客户端复用同一个 key（这在"超时重试"里很常见），
就会连续 10 分钟下不了单，而且提示是"重复提交"，和真实原因（参数错）毫无关系。

### 修法

把入参校验挪到加锁之前：先 `mergeItems`，再 `acquireIdempotentLock`。
校验失败时锁还没加，自然不存在泄漏。参数校验本来就不该占用幂等锁——
它既不产生副作用，也不该被当成"一次请求"。

修完实测同一个场景：合并超限 400 → 同 key 正常下单 **200**。

### 顺带把幂等的四条行为钉住

新增 `scripts/verify-idempotency.py`，四个场景全过：

| 场景 | 结果 |
| --- | --- |
| 参数错误后同 key 重试 | 400 → 200（不再被锁） |
| 同 key 连发两次 | 第二次 409/4003，库存只减 1 |
| 同 key 20 并发 | 成功 1 单、被拒 19、库存减 1 |
| 不同 key 20 并发 | 20 单全成功，库存减 20 |

单测补了一个 `should_not_take_idempotent_lock_when_item_validation_fails`：
断言校验失败时 `cacheHelper.markIfAbsent` **一次都没被调用**。这个断言比"下单失败"更本质——
它盯的是"锁有没有被碰过"，而正常路径永远看不出这个差别。

单测总数 128 → 129。

### 另一个发现：`CacheKeys.orderIdempotentResult` 是死代码

它的定义存在，但全仓库没有任何地方使用。和上一轮的 `ORDER_CREATED` 一样，
属于预留但没落地的设计。查幂等相关问题时不要被它误导。

---

## 2026-12-10（第二十五轮）：支付与超时关单的竞态

订单在 15 分钟边缘时，两条链路同时在改它的状态：`OrderTimeoutCloseJob` 关单并回补库存、
`PaymentSucceededListener` 推进成 PAID。这条路径从来没在"两边都到"的情况下验过，
而它出错的后果是钱货两空——用户付了钱、订单被关、库存还回补了。

### 实测：两个方向都收口

新增 `scripts/verify-pay-close-race.py`，两个场景：

**场景 A（关单先到、支付后到）**：下单 → 把 `create_time` 改到 16 分钟前 → 等真正的
关单任务把它关掉 → 再发支付回调。

| 步骤 | 实测 |
| --- | --- |
| 关单 | 库存 430 → 431（回补 1 件） |
| 关单后支付回调 | 200 |
| 12 秒后订单状态 | 仍是 CANCELLED |
| 退款 | 自动建了退款单 |
| 库存 | 431 未再变动 |

这是最关键的场景：钱收了、单关了，必须自动退，不能静默吞掉。

**场景 B（支付先到、关单后到）**：4 单同时处于超时窗口，支付回调并发打入。
结果 4 单全部 PAID，库存 431 - 4 + 0 = 427，守恒。

这里如实说明一点：B 里支付回调总是比关单任务快（回调是即时的，关单 60 秒一轮），
所以 6 单全 PAID、没有一单被关。也就是说 B 验证的是"已支付的单不会被关单任务误杀"
（`findTimeoutUnpaid` 只捞 PENDING_PAYMENT），不是"关单处理到一半时支付插进来"。

后者是毫秒级窗口，脚本压不稳。但它不需要压：`markPaid` 与 `markCancelled` 都是
`UPDATE ... WHERE status='PENDING_PAYMENT'`，单语句原子更新，InnoDB 行锁保证两个事务
不可能同时成功。这个性质由数据库给，不是应用层凑出来的。

### 写脚本时踩的坑

场景 B 第一次跑报了库存不守恒，查下来是脚本自己的问题：基线库存读在**下单之后**，
等于把已扣的几件算进了基线，等式永远差一个下单数。业务是对的，用例是错的——
这种时候必须先把用例本身查清楚，不能顺手改判据让它变绿。

### 这轮也没改业务代码

关单前查支付状态、条件更新、迟到支付自动退款，这套逻辑本来就是对的。产出是证据 +
一个能守住它的回归用例，已接进 CI（这一步要 3–4 分钟，是流水线里最慢的，因为它等的是
真实的关单任务，不是模拟）。

---

## 2026-12-10（第二十四轮）：多商品交叉下单，验证加锁顺序

前面所有压测都是单商品 1001，`normalize` 里"按 productId 升序固定加锁顺序"这段
从来没被验证过——单商品永远压不出交叉等待。这一轮补上，并且做了负控实验。

### 先证明这个用例能压出问题

新增 `scripts/stress-multi-item.py`：两个商品、顺序相反、同时进场（奇数号买
[1001,1002]，偶数号买 [1002,1001]），断言全成功、库存准确、日志无 Deadlock。

直接跑是通过的，但"通过"本身说明不了什么——可能是压力不够、压根没产生竞争。
于是临时把 `normalize` 的 `TreeMap` 换成 `LinkedHashMap`（保持入参顺序、不排序），
重建镜像再跑同样参数：

| 库存侧实现 | 结果 |
| --- | --- |
| TreeMap（升序） | 5 轮 × 30 并发 = 150 单全成功，0 次 Deadlock |
| LinkedHashMap（不排序） | 第 1 轮 11 单 503，第 2–4 轮全部 503，共 118 单失败，日志 **65 次 Deadlock** |

负控里还能看到一个连带效应：死锁失败足够多之后熔断器打开，后面几轮直接快速失败，
所以第 2–4 轮是 0 成功。也就是说**没有排序时，一次交叉下单压力就能把库存服务打瘫十几秒**，
而不是偶发一条 500。

恢复 TreeMap 后同参数复跑：150 单全成功、零死锁。排序不是形式主义，是这条链路的必要条件。

### 这轮没改业务代码

`normalize` 本来就是对的，这轮产出的是**证明它对的证据**，以及一个能守住它的回归用例，
已接进 CI 集成阶段（20 并发 × 3 轮）。

顺带记录一下环境事实：`t_inventory` 里其实有三个商品，1001、1002、1003，
以前只用过 1001。这个脚本默认用 1001/1002，并把两者库存重置为 200。

---

## 2026-12-10（第二十三轮）：Kafka 不可用时的下单行为

上一轮末尾我判断"发消息那段没做失败隔离，Kafka 不可用时很可能让已扣库存的订单抛异常"。
**又猜错了，但这次猜错的方向是好的**：`publishOrderCreated` 本来就有 try-catch，
`DomainEventPublisher` 也是异步（`whenComplete` 里记日志），下单不受影响。

### 实测：Kafka 停掉，下单四件事都对

| 场景 | 结果 |
| --- | --- |
| 停 Kafka 后连下 5 单 | 全部 200 |
| 库存扣减 | 86 → 81，按成功单数准确扣 |
| 事件 | 异步丢弃，日志 5 条「事件发送失败」 |
| 恢复 Kafka 后 | 下一单即 200，offset 280 → 281，事件真的写进去了 |

不需要重启 order-service，producer 自己重连。

### 真正的发现：2 秒阻塞只在"元数据已失效"时出现

同一个"Kafka 挂掉"场景，实测有两种表现：

- 服务一直跑着、元数据还在 producer 缓存里 → 下单 **0.10 秒**，`send()` 直接进累加器就返回；
- 服务重启过、或元数据已过期 → `send()` 真的等，耗时 ≈ `max.block.ms`。

而 `max.block.ms` 原来是 2000，也就是这种情况下每单白等 2 秒。这 2 秒是**同步占着 Tomcat
线程**的：Kafka 长时间不可用时，若请求速率够高，线程池会被占满，连不查 Kafka 的接口也一起卡住。
改成 **500ms**（order 与 payment 两处），同一个"元数据失效 + Kafka 挂掉"的场景实测：

| max.block.ms | 停服期间耗时 |
| --- | --- |
| 2000 | 2.08–2.25s |
| 500 | 585ms（p50） |

冷启动风险也验了：改完重建 order-service，等 healthy 后立刻下单，offset 277 → 280，
三条事件全部写入、失败日志 0 条。500ms 足够覆盖冷启动拉元数据。

### 顺带记录一个事实：ORDER_CREATED 目前没有消费者

全仓库只有 `KafkaTopics.ORDER_CREATED` 的常量定义，没有任何 `@KafkaListener` 订阅它。
也就是说这个事件现在是空转的——留着当扩展点可以，但它不承担任何业务职责，
**排查"订单状态不对"时不要往这个事件上找**。真正兜底的是 `PaymentReconcileJob` 对账。

真要说业务影响，是 payment 侧的 `PAYMENT_SUCCEEDED`：它有消费者（order 的
`PaymentSucceededListener`），丢了会让订单停在待支付，靠对账任务补。所以这次两处一起调。

### 新增验证脚本

`scripts/verify-mq-down.py`：停 Kafka → 打 N 单 → 断言全 200、库存准确、日志真有发送失败 →
起 Kafka → 断言 offset 增长。已接进 CI。

判据里最要紧的是"offset 必须增长"：只看"恢复后不报错"抓不到"事件被静默吞掉"，
而这个 bug 只有在有人真去消费时才暴露，那时已经晚了。

写脚本时踩到一个坑：compose 里 kafka 没有 healthcheck（只有 `service_started`），
`docker inspect` 查健康状态始终是空的，得改用"能不能读到 topic offset"作为就绪判据；
而且 broker 刚起时命令会退成功但只输出 WARN，解析不到分区必须返回 `None` 而不是 0，
否则 0 会被当成正常基线，"offset 有增长"就永远成立、用例等于没写。

---

## 2026-12-10（第二十二轮）：把集成验证接进 CI

前面二十一轮的所有验证——冒烟、并发压测、故障注入——都是本机手动跑的。
CI 里只有一个 `verify` job，跑格式、静态检查和 128 个单测，**等于回归保护缺了一半**：
单测全绿但服务起不来、接口连不通、并发超卖，CI 一样给绿灯。

### 新增 integration job

`.github/workflows/build.yml` 增加一个 `needs: verify` 的 job，顺序是：
构建镜像 → 起 7 个业务服务 + MySQL/Redis/Nacos/Kafka → 等全部 healthy →
`smoke.py` 26 项 → `stress-order.py` 20 并发抢 5 → `verify-degrade.py` 停服验降级。

几个取舍：

- **不起监控四件套**（prometheus / alertmanager / grafana / zipkin）。业务链路不依赖它们，
  少四个容器能让 7 个 JVM 在 runner 上跑得宽松些。告警相关的验证仍留在本机做。
- **stock 判断交给脚本自己**。`stress-order.py` 本来就会断言"成功数等于库存、失败必须全是 3001"，
  CI 不需要再写一遍判据，只要它非零退出就红。
- **失败必留证据**。失败时把 15 个容器的日志打成 artifact，否则 CI 上出问题只能靠猜。
- **`if: always()` 清理**，带 `-v` 删卷。否则下一次跑会带着上一次的数据库状态，
  压测结果就没法解释。

### 顺手修掉一个会在 CI 上错位的默认值

`verify-degrade.py` 里给 `docker compose` 传的是 `MYSQL_PORT=os.environ.get(..., "3307")`——
3307 是本机为了避开占用定下的端口。CI runner 上 3306 是空的，栈会用默认 3306 起，
而脚本还按 3307 去算，两边对不上。改成 job 级显式声明 `MYSQL_PORT: 3306`，
让栈和脚本读同一个变量。本机不设，仍走 3307。

同时修了 `stress-order.py` 文档里把 MySQL 密码写成 `root` 的错误示例。

### 首次运行结果

`17e32ba` 一次通过，两个 job 合计 302 秒：

| 步骤 | 耗时 |
| --- | --- |
| mvn verify（128 单测） | 41s |
| 打包 | 21s |
| 构建 7 个镜像 | 19s |
| 启动全栈 | 45s |
| 等待 healthy | 87s |
| 冒烟 26 项 | 15s |
| 并发抢购 | 1s |
| 故障注入 | 45s |

维护成本可以接受：一个 PR 多花 4 分钟，换来"改坏了接口或并发语义 CI 会红"。

---

## 2026-12-10（第二十一轮）：纠正上一轮的误判，补上下游不可用的验证

上一轮结尾留了个"下单 p50 到 7.3 秒，长事务持锁，下一轮拆事务"的遗留项。
这一轮先验证它，**结论是判断错了**：

### 误判：p50 7.3 秒不是长事务，是冷启动

`OrderService.create` 上根本没有 `@Transactional`，事务只包在 `OrderPersistService`
的单个方法里，"长事务持锁"不成立。同一条件连跑三轮实测：

| 轮次 | 总耗时 | p50 | max |
| --- | --- | --- | --- |
| 第 1 轮 | 0.68s | 0.57s | 0.67s |
| 第 2 轮 | 0.31s | 0.25s | 0.31s |
| 第 3 轮 | 0.37s | 0.29s | 0.36s |

只打库存内部接口（绕开订单链路）是 0.09s。7.3 秒那次是 order-service 刚重建、
第一次发 Feign 请求，JIT 与连接池都是冷的。**没有改架构**——为一个不存在的问题
去拆事务或上"预占+确认"，只会换来更多复杂度和一致性风险。

教训：压测数字要区分"稳态"和"冷启动"，否则很容易顺着一个假问题改坏架构。

### 补上从来没验过的场景：下游真的挂掉

前面二十轮验的都是"正常路径"，唯一验过的异常是业务失败（库存不足）。
这次把库存服务停掉，看用户到底会看到什么（`scripts/verify-degrade.py`）：

- 响应全部是 503「库存服务暂不可用」，不是 500、不是超时、不是假成功；
- 库存一件都没被扣（18 次失败前后都是同一个数）——宁可卖不出去，也不能少卖；
- 连续失败后熔断真的打开，日志出现 `CircuitBreaker ... is OPEN`，之后是 CallNotPermitted
  的快速拒绝；
- 把服务拉起来后熔断自动闭合，第一次试探就恢复 200，不需要重启 order-service。

这一步同时反向证明了上一轮的 `ignore-exceptions: BizException` 没有把熔断能力废掉：
业务失败不计数，真故障照样熔断。

### 顺带修掉：建连超时过长，停服后每个请求白等 2 秒

停服后画耗时曲线（每 2 秒打一次）：

| 时间 | 改前 | 改后 |
| --- | --- | --- |
| 第 0–4 秒 | 2050ms | 600ms |
| 熔断打开后 | 25–36ms | 36–112ms |

同机容器之间 RTT 是微秒级，`connect-timeout: 2000` 纯属浪费：实例刚停的那几秒
TCP 连不上又拿不到 RST，请求就一直等到超时。改成 order/auth 500ms、网关 1000ms。
单次最坏等待从 2.05 秒降到 0.6 秒，`verify-degrade.py` 的 p50 从 1052ms 降到 111ms。

### 验证

- `scripts/verify-degrade.py`（新增）PASS：503 语义、熔断打开 12 次、库存未动、自动恢复；
- `scripts/smoke.py` 26/26；
- `mvn verify` 128 个单测全绿。

---

## 2026-12-10（第二十轮）：并发超卖验证，挖出四个高并发下才暴露的缺陷

20 个线程用 `threading.Barrier` 同时抢 5 件库存（库存先改到 5 并清缓存），
目标不只是"不超卖"，还要看失败原因对不对。第一轮结果：**3 单成功 + 17 个 503**，
查库确认没有超卖也没错位，但 17 个 503 说明链路有真问题，四轮压测共挖出四个。

### 缺陷 1：库存冲突用了 409，被 Feign 降级成"服务不可用"

`deductOne` 重试 3 次耗尽后抛 `BizException(ErrorCode.CONFLICT, ...)`，409 传回 order 服务后，
`BizExceptions.isBusiness` 只认 `code >= 1000`，409 < 1000 被判成"下游故障"，
`InventoryClientFallbackFactory` 遂把它翻译成 503「库存服务暂不可用」——前端拿不到"库存不足"。

**修复**：
- `yichen-common-core/.../enums/ErrorCode.java`：`CONFLICT` 上加注释，明确禁止把它当跨服务的业务结论；
- `InventoryMapper` 不再走"读-判断-改 + 乐观锁重试"，改为一条原子条件更新（见缺陷 2），
  冲突路径直接消失，3001 成为扣减失败的唯一语义。

### 缺陷 2：乐观锁在并发下把"库存不足"全变成"冲突"

原来的 `deductOne` 是查库存 → 比较 → `updateById`，20 并发下 19 个版本冲突，
3 次重试几乎必然全失败。结果是本该拿到"库存不足"的 15 个请求和一个本可成功的请求全变成"冲突"。

**修复**：`InventoryMapper` 新增两条 `@Update`：

```sql
update t_inventory set available = available - #{q}, version = version + 1, update_time = now()
 where product_id = #{id} and available >= #{q} and deleted = 0
```

影响 0 行就是库存不足（再查一次只为把"剩余 N 件"写准）。`version` 手动 +1，
否则之后用 `updateById` 的地方会全部更新失败。`increaseOne` 同样改成原子回补。
`MAX_RETRY` 与重试循环一并删除。

### 缺陷 3：熔断器把"库存不足"记成故障，抢购一开卖就全员 503

`resilience4j.circuitbreaker` 只配了失败率阈值，没排除业务异常。
15 个"库存不足"连续失败，直接把 `InventoryClient#deduct` 打成 HALF_OPEN，
之后连库存充足也进不来，全部 fallback 成 503。日志证据：
`CircuitBreaker 'InventoryClientdeductInventoryDeductRequest' is HALF_OPEN and does not permit further calls`。

**修复**：
- 新增 `yichen-common-core/.../exception/DownstreamException.java`：表示下游基础设施故障；
- `FeignErrorDecoder` 按"能不能靠重试解决"分类：业务码（>=1000）与 4xx 抛 `BizException`，
  5xx 抛 `DownstreamException`。分类不能只看 body 里的码——实测这个 Feign 版本在 4xx 时
  `response.body()` 是 **null**（登录密码错的 401 body 完全读不到），只能按状态兜底；
- `GlobalExceptionHandler` 增加 `DownstreamException` 分支，统一成可重试的提示；
- `yichen-order-service/application.yml` 增加 `ignore-exceptions: BizException`。

### 缺陷 4（第四轮压测才暴露）：同一秒的订单号会撞

订单号原来是"秒级时间 + 4 位随机"，20 并发同秒落 5 单时随机数撞了，
`uk_order_no` 报 `DuplicateKeyException`，整单 500，还得把刚扣的库存回滚回去。

**修复**：`OrderNoGenerator` 改为"秒级时间 + 2 位节点号 + 4 位秒内自增"，
同一实例同一秒绝不会重复；多实例靠节点号区分（主机名哈希后两位），
真要横向扩容应换 Redis 号段或 Snowflake。

### 验证

| 轮次 | 结果 | 说明 |
| --- | --- | --- |
| 第 1 轮（改前） | 3 成功 / 17 个 503 | 库存 5→2，无超卖但失败语义全错 |
| 第 2 轮（只改库存服务） | 5 成功 / 15 个 503 | 库存 5→0，撞上熔断器 |
| 第 3 轮（改熔断后） | 5 成功 / 14×3001 + 1×500 | 撞号，库存回补后剩 1 |
| 第 4 轮（改订单号后） | **5 成功 / 15×3001** | 库存 5→0，无降级、无超卖、原因准确 |

- 每轮都查库确认：`DEDUCT` 条数 = 成功单数、`ROLLBACK` 无错位、`available` 与订单数对得上；
- 超时关单回补也顺带验证：10:53 那批 5 单在 11:08 被 `OrderTimeoutCloseJob` 关闭，
  `increaseAvailable` 原子回补 5 次全部成功；
- `smoke.py` 26/26、`mvn verify` 128 个单测全绿。

### 新增文件

- `scripts/stress-order.py`：可复现的并发压测，自带判读（成功数必须等于库存，
  失败必须全是 3001，出现 503 或超卖直接 FAIL）；
- `yichen-common-core/.../exception/DownstreamException.java`；
- `yichen-services/yichen-order-service/src/test/java/.../support/OrderNoGeneratorTest.java`
  （5000 个号连发不重复、格式断言）。

### 遗留（下一轮）

- 下单主流程里"扣库存 → 插订单 → 创建支付单 → 发 Kafka"在同一个事务内，
  库存行锁被持有到事务提交，5 个成功订单实际串行，p50 到 7.3 秒。应把扣减拆成独立事务
  或改成"预占 + 确认"两段式。
- 压测订单会累积成待支付单，15 分钟后被自动关单并回补库存，压测前后要对齐库存基线。

---

## 2026-12-10（第十九轮）：补齐 user / product 单测

测试数量一直是 99 个，但分布很不均：order 31 个、payment 45 个，而 product **0 个**、
user 只有 3 个。这不是"代码简单所以不用测"——这两个服务覆盖的是注册查重、密码校验、
账号禁用、商品上下架，全是最常被顺手改坏的地方。

### 补了什么

`UserServiceTest` 从 3 个扩到 16 个，覆盖：

- 注册：用户名已存在、密码必须经 encoder 处理、默认角色 `USER`、空白昵称回退成用户名；
- 凭证校验：用户不存在、密码不匹配、账号禁用、正常返回 `enabled=true`；
- 查询：缓存命中不查库、未命中回源并写缓存、用户不存在、越权 403（原有）；
- 修改：只更新非 null 字段（电话/邮箱不能被 null 清空）、改完删缓存、目标不存在。

`ProductServiceTest` 从 0 建到 10 个，覆盖：

- 新建商品必须是 `ON_SALE`，否则下单链路查不到可售状态；
- 缓存命中/未命中两条路径；
- 非法状态值被拒且不碰数据库；
- 改状态后必须删缓存（否则下架了详情还返回旧状态）；
- `getSnapshot` 不走缓存——它是下单判定的依据，缓存里可能是下架前的旧状态。

总数 99 → **122**。

### 怎么确认这些测试真能失败

一次全绿反而可疑，所以做了变异验证：往主代码里注入缺陷，看测试会不会红。

| 注入的缺陷 | 结果 |
| --- | --- |
| `changeStatus` 里删掉 `cacheHelper.delete(...)` | `should_change_status_and_evict_cached_detail` 失败 ✓ |
| `register` 里昵称不再回退成用户名 | `should_register_with_default_role_and_nickname_fallback` 失败 ✓ |

两次都精确命中对应用例，改回后重新验绿。这一步比"122 个测试通过"本身更能说明测试有牙。

## 2026-12-10（第十八轮）：群机器人适配层

第十四轮的告警只落到本地 `/tmp/yichen-alerts.jsonl`。真要发到飞书/钉钉，还差一层：
这两家的机器人都只认自己的格式（飞书 `{"msg_type":"text",...}`、钉钉 `{"msgtype":"markdown",...}`），
Alertmanager 直连会 400。

### 加了什么

`scripts/alert-forward.py`：监听 `:9100/alert` 收 Alertmanager 的 webhook，翻成对应渠道的
结构再 POST 出去，两个渠道靠环境变量二选一：

```bash
ALERT_FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/xxx scripts/alert-forward.py
ALERT_DINGTALK_WEBHOOK=https://oapi.dingtalk.com/robot/send?access_token=xxx scripts/alert-forward.py
```

支持飞书签名校验（`--feishu-secret`，HMAC-SHA256 + base64，按官方算法）与 `--dry-run`。

### 三个实跑核对出来的细节

- **飞书 text 消息不解析 markdown**。第一版给告警名加了 `**加粗**`，转发出去发现群里会
  原样显示星星。钉钉是 markdown、飞书是纯文本，现在按渠道区分加粗，同一个 `format_alert`
  用 `bold` 参数控制。
- **投递失败要返回 502**，不能吞掉。返回 200 的话 Alertmanager 认为送达，告警就丢了；
  502 会让它按默认策略重试。
- **改完脚本必须按端口杀进程**。`pkill -f` 在这台机器上不可用（`Cannot get process list`），
  第一次重启时旧进程占着 9100，新进程直接 `Address already in use` 退出，curl 打到的还是旧代码——
  看着像"改了没生效"。用 `lsof -tiTCP:9100 -sTCP:LISTEN` 拿 pid 再 kill 才可靠。

### 验证到什么程度

用本地假端点（只落盘并回 `{"code":0}`）跑通了完整链路，核对过：firing/resolved 图标与文案、
字段缺失不打印 `None`、飞书文本无星号、失败返回 502、dry-run 不发送。

**真实群里的效果还没验**——这一步必须有用户自己的 webhook 地址，没有替代办法。
`alertmanager.yml` 里已经把 `group-bot` 的配置写好，填上地址、改 `route.receiver` 即可。

## 2026-12-10（第十七轮）：统一接口文档入口

springdoc 早就接进来了，每个服务也有自己的 `/v3/api-docs`，但六个入口散在 8200~8205 上，
想看全貌得挨个开——文档写了等于没写。

### 网关聚合

网关本身就是 WebFlux 应用，直接用它自己的 springdoc 做聚合，不额外起文档服务：

- 新增 6 条路由 `/docs/<服务>/v3/api-docs` → `lb://<服务>`，用 `SetPath=/v3/api-docs` 改写。
  这里特意不用 `StripPrefix`：文档路径本来就没有 `/api` 前缀，剥一层就变成
  `/docs/auth/v3/api-docs` 了；
- `springdoc.swagger-ui.urls` 列出 6 份文档，UI 右上角下拉切换；
- 网关安全配置放行 `/docs/**`。

入口：`http://127.0.0.1:8088/swagger-ui.html`。

### 两个必须改的细节

**servers 要指向网关。** 不配时 springdoc 填服务自己的地址：本机进程跑是
`http://127.0.0.1:8204`，看着没问题；进了容器就变成 `http://172.21.0.15:8204`，
Swagger UI 里 Try it out 全部超时，而且报错是浏览器网络错误，很难联想到是文档元数据的问题。
现在统一在 `OpenApiConfiguration` 里写成 `http://127.0.0.1:8088/api`，路径前缀 `/api` 正好对上
网关路由，请求会老老实实经过鉴权和限流。

**内部接口要藏起来。** `/internal/**` 靠 `X-Internal-Key` 保护，不该出现在对外文档里。
六个内部控制器（payment 三个、user/product/inventory 各一个）加了 `@Hidden`，
对外接口从 29 个降到 17 个：

| 服务 | 对外接口 |
| --- | --- |
| auth | 4（login / refresh / logout / me） |
| user | 3 |
| product | 3 |
| inventory | 1 |
| order | 3 |
| payment | 3 |

顺带把标题从统一的「yichen-cloud 微服务接口文档」改成「<服务名> 接口文档」，
六份文档聚在一起时，导出的 JSON 也分得清。

### 实跑结果

- 6 份文档经网关全部可取，标题、路径数、`servers` 均符合预期，内部接口 0 条；
- 按文档里 `servers + path` 拼出的 URL 实际发请求：6 个服务全部到达（200，或路径参数没填的 400），
  没有 404/502，说明聚合层与网关路由的拼接是对的；
- `smoke.py` 26/26。

### 一个偶发现象

容器重启后立刻跑 `smoke.py`，「user 健康」偶尔报 TimeoutError；隔 20 秒重跑就全绿，
直连 `:8201/actuator/health` 只要 24ms。是重启后首次请求的冷启动开销，不是服务没起来——
容器 `healthy` 之后再多等 20 秒即可。

## 2026-12-10（第十六轮）：业务服务镜像化

到第十五轮为止，8 个中间件都在容器里，7 个业务服务却还靠 `start-all.sh` 在本机起。
换一台机器，得先装 JDK、配好 JAVA_HOME、再跑一遍脚本——这算不上「能跑起来」。

### 镜像怎么做的

`deploy/Dockerfile` 只有一个：`eclipse-temurin:21-jre` + `COPY target/*.jar`，6 行。
编译留在宿主机，因为 7 个服务共用一套父子工程，在镜像里各跑一次 Maven 会把依赖下载 7 遍，
出问题也无从下手。约定顺序因此固定为「先 `mvn package`，再 `docker compose build`」。

compose 里 7 个服务的 `build.context` 指向各自模块目录，`dockerfile` 用
`../../deploy/Dockerfile`（Dockerfile 不必在上下文内），一份文件服务 7 个镜像。

### 配置怎么迁过去的

`application.yml` 原本就用 `${MYSQL_HOST:127.0.0.1}` 这类占位符，所以一行代码没改，
只在 compose 里加了一份 `x-java-env` 锚点注入容器内地址：

```yaml
NACOS_SERVER_ADDR: nacos:8848
MYSQL_HOST: mysql
KAFKA_BOOTSTRAP_SERVERS: kafka:9092
ZIPKIN_ENDPOINT: http://zipkin:9411/api/v2/spans
```

宿主映射出去的 3307 / 29092 和容器内监听的 3306 / 9092 是两套值，这是容器化最容易踩的地方。
`SERVER_PORT` 只有网关需要（其余服务端口写在 yml 里）。

健康检查用 `bash -c 'echo > /dev/tcp/127.0.0.1/<port>'`：jre 镜像里没有 curl 也没有 wget，
而 eclipse-temurin 自带 bash，`/dev/tcp` 是零依赖的端口探测。

### 实跑结果

- `mvn verify` 全绿后 `docker compose build` 7 个镜像，构建 20 秒内完成（只 COPY jar）；
- `up -d` 后约 **75 秒** 7 个业务容器全部 `healthy`（等 mysql/nacos/redis 健康才起服务）；
- `smoke.py` **26/26** 通过，支付后订单 3 秒内变 PAID，退款、取消、库存一致性全部正常；
- Prometheus 7 个 target 全部 `up`，`sum(up{job="yichen-services"}) = 7`；
- 定时任务单独验证：把 `YICHEN_ORDER_TIMEOUT_MINUTES` 临时设为 0，下一个不支付的订单，
  45 秒后变 `CANCELLED`，库存 44→43→44（扣减后回补），确认容器里 `@Scheduled` 正常。

### 两个坑

- **`sum(up)` 一度是 14**。Prometheus 重启后，旧的 `host.docker.internal:*` 序列还留在 TSDB 里，
  instant query 默认回看 5 分钟，于是新旧各 7 条同时返回。等 5 分钟旧序列过期就正常了——
  看板上「在线实例」在切换方式后的几分钟内会翻倍，不是配置错误。
- **订单超时任务「没报错」不等于「在跑」**。它在没有候选订单时直接 `return`，一条日志都不留。
  只能用把阈值压到 0 的办法验证，这个手法已写进 `docs/TESTING.md`。

### 两种运行方式

容器化（`docker compose up -d --build`）适合交付与整栈回归；本机进程（`scripts/start-all.sh`）
适合改一个服务就重启一个。两者端口完全相同，不能同时跑；切回本机进程还要把
Prometheus 抓取目标改回 `host.docker.internal:<端口>`，README 与 TESTING 都已标注。

## 2026-12-10（第十五轮）：Grafana 看板与压测

第十四轮把告警打通了，但指标只有 Prometheus 的裸数据，Grafana 容器跑着却是空的；
限流阈值、延迟阈值这些数字也从来没被真实流量碰过——全是"看着合理"。

### 加了什么

- `deploy/grafana/provisioning/`：数据源（Prometheus，固定 uid `prometheus`）与看板 provider，
  容器起来自动加载，不用手工点；
- `deploy/grafana/dashboards/yichen-overview.json`：8 个面板——在线实例 / 总 QPS / 5xx 比例 /
  429 速率四个数字，各服务 QPS / P95 / 堆内存 / 实例存活四张图，并挂了 `ALERTS` 标注，
  告警触发时图上直接标出来；
- `deploy/docker-compose.yml`：grafana 挂载 provisioning 与 dashboards 两个目录（只读）。

### 压测数据（ab，打网关）

| 场景 | 请求 | 并发 | 结果 |
| --- | --- | --- | --- |
| 登录（限流 10 QPS） | 200 | 10 | 190 个 429、10 个放行，0.43 秒跑完；客户端发出速率 469/s |
| 商品列表（无限流） | 1000 | 20 | 0 失败，205 QPS，均值 4.9ms，P95 **176ms**，P99 253ms |

限流是 fail-fast：469 QPS 是"发出"速率，绝大部分被立即拒绝，真正放行就是 10 QPS。
原来那批阈值（auth 10 / order 50 / payment 30）在压测下表现符合预期。

### 三个发现

- **指标查得太早会误判成"没有指标"**。压测 0.4 秒结束，5 秒后查 `status="429"` 是空的——
  Prometheus 15 秒才抓一次。等下一轮抓取后，网关的 429 计数是 200，与 ab 的 190 个 Non-2xx 对得上
  （差值来自基准请求）。
- **被限流的请求 `uri` 标签是 `UNKNOWN`**。拒绝发生在路由匹配之前，所以指标里区分不出是
  auth 还是 order 被限流。告警按 `sum by (application)` 聚合不受影响，但排查时要知道这一点。
- **`for: 5m` 需要压力持续 5 分钟以上才可能 firing**。第一次压了 4.6 分钟，429 速率冲到 1.93/s，
  告警进了 `pending` 却始终没 firing——压测一停，5 分钟窗口里的速率就衰减到阈值以下，计时不断重置。
  这不是规则配错，是测试设计问题：想验证 for，就得让条件连续成立满整个 for 时长。

## 2026-12-10（第十四轮）：告警投递

前十三轮里 `deploy/prometheus/rules.yml` 那 5 条规则一直是"只算不通知"：Prometheus 会把
`YichenServiceDown` 标成 firing，但没有任何东西把它送到人面前。运维闭环里限流、重试、DLT、
对账、超时回补都有了，唯独"出事了要让人知道"是空的。

### 加了什么

- `deploy/alertmanager/alertmanager.yml`：route + webhook receiver 指向本地接收端，
  `group_wait` 压到 10s（默认 30s，本地验证不用干等）；
- `deploy/prometheus/prometheus.yml`：加 `alerting` 段指向 `alertmanager:9093`；
- `deploy/docker-compose.yml`：加 alertmanager 容器（9093，配置只读挂载）；
- `scripts/alert-sink.py`：本地告警接收端，逐条打印摘要并落盘 `/tmp/yichen-alerts.jsonl`；
- `scripts/verify-alert.sh`：停 inventory → 等 firing → 恢复 → 等 resolved，共 13 项检查。

### 验证（13 项全过，约 2 分钟）

- 停 inventory 后约 100 秒收到 firing：`YichenServiceDown` / `host.docker.internal:8203` / critical；
- Alertmanager `/api/v2/alerts` 同步可见该告警；
- inventory 拉回后收到 resolved，说明 `send_resolved: true` 生效；
- 落盘 JSON 的 labels（alertname/instance/severity）与 annotations.summary 完整。

### 两个坑

- **`docker compose up -d` 在 3306 被占时整批失败**。compose 里是 `${MYSQL_PORT:-3306}`，
  默认 3306，而本机 3306 被另一套项目占着，mysql 起不来还连带中断 nacos/prometheus/grafana。
  必须 `MYSQL_PORT=3307 docker compose up -d`。README 原来写的是 3306，与实际不符，已改正。
- **`$VAR）` 全角括号紧跟变量，第 6 次踩**。`bad "Prometheus 不可达（$PROM），..."` 直接报
  `PROM: unbound variable`——全角右括号被当成变量名的一部分。脚本里统一改成 `${PROM}`。

### 还差一步

真发到群里还差适配层：飞书/钉钉机器人的报文结构与 Alertmanager 的 webhook JSON 不同，
直接把机器人 URL 填进 receiver 会 400。配置示例已写在 `alertmanager.yml` 的注释里，
需要时再加一个把 JSON 转成 `{"msg_type":"text","content":{"text":"..."}}` 的小服务。

## 2026-12-10（第十三轮）：代码规范与 CI

前十二轮的验证全靠手工命令，代码本身没有任何机器校验：没有格式化工具、没有静态检查、没有 CI。
`OrderService` 里最长一行 147 字符也没人拦。

### 加了什么

- `.editorconfig`：UTF-8、LF、4 空格，YAML 用 2 空格，IDEA/VSCode 直接读到；
- Spotless + palantir-java-format（120 列、4 空格），绑在 `verify` 阶段；选 palantir 而不是
  google-java-format，是因为现有代码就是 4 空格，google 的 2 空格会把 200 多个文件全部重排；
- Checkstyle 22 条规则（`config/checkstyle/checkstyle.xml`）。刻意不追求规则数量，只留"写错了会出事"的：
  空 catch、`NeedBraces`、`StringLiteralEquality`、`MissingSwitchDefault`、`FallThrough`、
  `AvoidStarImport`、`EqualsHashCode`、命名约束等。缩进换行这类格式规则一条没加——那是 Spotless 的活，
  两边重叠只会互相打架；
- `config/checkstyle/suppressions.xml`：测试方法名按 BDD 习惯写 `should_xxx_when_yyy`，
  日志字段用 `log`（全项目 26 处统一），这两项豁免，生产代码仍要求标准驼峰与全大写常量；
- `.github/workflows/build.yml`：JDK 21 + `mvn -B -ntp verify`，push/PR 都跑，失败时上传 surefire 报告。

### 摸到的两个坑

- **`${config_loc}` 在 `mvn checkstyle:check` 下不可用**。官方示例用 `SuppressionFilter` + `${config_loc}`，
  直接命令行调用目标时该属性未注入，报 `Property ${config_loc} has not been set`。
  改用插件的 `<suppressionsLocation>` + `${checkstyle.suppressions.file}` 才稳。
- **首次校验的 7 条违规里，6 条是测试方法名、1 条是 `log` 字段**。这提醒了一件事：
  规则集的默认值与项目既有约定一定会冲突，与其把代码改成规则的样子，不如先想清楚哪个是对的。
  测试名和 `log` 保留原样（可读性更好、与 Lombok 一致），改成豁免。

### 验证

- `mvn verify` 全绿，`Total time: 01:35 min`：格式化校验 → 静态检查 → 99 个单测；
- 格式化影响 173 个文件（1089 增 / 956 删），全部是换行与缩进重排，逻辑零改动，单测前后一致；
- 提交前确认过 Spring Boot 4.0.10、Spring Cloud 2025.1.5、Spring Cloud Alibaba 2025.1.0.0
  三个 BOM 在 Maven Central 都能拉到（HTTP 200），CI 不需要额外配镜像。

顺带改了 `InventoryServiceTest` 里的 `FLOW_ORDER` → `flowOrder`：它是给断言用的状态容器，
不是常量，大写命名会误导。

## 2026-12-09（第十二轮）：一键启停

前十一轮每次改完代码，都要手工 `jps` 取 pid → `kill -9` → 拼一长串 `nohup` → 轮询健康 → 记日志路径。
这套动作重复了十几次，踩过的坑一个不少，全部固化进两个脚本。

### 1. `scripts/start-all.sh`

- 一次起 7 个服务，日志固定写 `/tmp/run-<jar 名>.log`，pid 落 `.run/<jar 名>.pid`；
- **端口已在监听就跳过**，所以重复执行是安全的，不会起两份；
- 起完逐个 `/actuator/health` 轮询（默认 90s），哪个没起来就打印它日志的尾部 20 行——不用再去 tail；
- 启动前检查 MySQL/Redis/Nacos/Kafka 是否可达，缺了只警告不阻塞（有时只想单起某个服务）；
- 支持只启指定服务：`scripts/start-all.sh order payment`；`JAVA_BIN`/`HEALTH_TIMEOUT`/`GATEWAY_PORT` 可覆盖。

### 2. `scripts/stop-all.sh`

- 优先按 pid 文件停，并校验该 pid 的命令行确实含目标 jar 名（防 pid 复用误杀）；pid 文件缺失时按 `jps` 兜底；
- **先收集、再统一发信号**：原来逐个"停一个等一个"，7 个服务各等 20 秒就是两分半；改成一次性发完再统一等，8 秒停完。

### 3. 网关默认端口从 8080 改成 8088

`server.port: ${SERVER_PORT:8088}`。本机 8080 被另一套服务占着，原来每次启动都得记得传环境变量，
忘了就撞端口。改默认值后 `java -jar` 直接起在 8088（已实跑确认 `Netty started on port 8088`）。
`deploy/prometheus/prometheus.yml` 与 README 里的 curl 示例同步改到 8088。

### 4. 一个意外发现：SIGTERM 在本机不生效

停服务时发 SIGTERM，`kill` 返回 0，但进程既不退出、日志里也没有任何 shutdown 记录，等 40 秒依然活着。
也就是说这些服务的关机钩子被卡住了（Kafka 消费者 / Nacos 注销最可疑），只能 KILL。
所以 `stop-all.sh` 默认只等 3 秒就强杀；需要优雅停机可 `GRACE_TIMEOUT=30`。
Kafka 消费端按 eventId 幂等，强杀后重投不会重复入账。

### 验证（主路径 + 异常路径）

主路径：

- `start-all.sh` 全量：47～71 秒起完 7 个服务，全部 `[OK]`；
- 重复执行：7 个全 `[SKIP]`，退出码 0；
- `stop-all.sh` 全量：8.5 秒；单服务 `stop order` → `start order` 正常；
- 未传 `SERVER_PORT` 直接 `java -jar` 网关，起在 8088；
- 起完 `smoke.py` 26/26、`verify-refund.sh` 9/9、`verify-callback.sh` 9/9。

启停循环压测（全停→全起→冒烟→全停→全起→复查）：

| 轮次 | 结果 | 耗时 |
| --- | --- | --- |
| 全量停止 | 7 个 `[KILL]`、进程 0、端口全释放、pid 文件清空 | 19.2s → **优化后 7.4s** |
| 全量启动 | 7 个 `[OK]`、7 端口全 200、7 个 pid 文件 | 1m20s |
| `smoke.py` | 26/26 | — |
| 全量停止（第二次） | 7 个 `[KILL]`、进程 0 | 7.4s |
| 全量启动（第二次） | 7 个 `[OK]`、进程 7 | 1m35s |
| 已运行时再执行 start | 7 个 `[SKIP]`，无误报 | — |

停止慢的那 19 秒是 `jps` 拖的：它每次启动一个 JVM 约 0.5～1 秒，7 个服务"收集 + 复查"两轮就 14 次调用。
改成进入收集阶段取一次快照、复查前再取一次，全程两次调用，耗时降到 7.4 秒。

一个实跑出来的时序坑：order 重启后立刻跑冒烟，会出现"支付成功但订单仍是 PENDING_PAYMENT"，
约 20～30 秒后重跑即全绿——Kafka 消费者 rebalance 还没完成，属于正常时序而非缺陷。
脚本现在会在启动过 order 时主动提示这一点。

异常路径（第一次只测了主路径，补测时挖出两个真 bug）：

| 场景 | 构造方式 | 期望 | 结果 |
| --- | --- | --- | --- |
| pid 文件指向无关进程 | 起 `sleep 300`，把它的 pid 写进 `.run/yichen-order-service.pid` | 无关进程不能被误杀，真正的 order 要被停 | **失败 → 已修**（见踩坑 1） |
| 端口被别的程序占用 | 用 `python3 -m http.server 8299` 占住，再 `GATEWAY_PORT=8299 start-all.sh gateway` | 报 `[CONFLICT]` 而不是"已运行" | **失败 → 已修**（见踩坑 2） |
| 服务正在启动时重复调用 | 后台起 order，一等到 8204 开始监听就立刻再跑一次 `start-all.sh order` | 不能报成端口冲突，更不能起第二个进程 | **失败 → 已修**（见踩坑 3、4） |
| 改了端口但旧进程还在 | gateway 跑在 8088 时执行 `GATEWAY_PORT=9999 start-all.sh gateway` | 立刻指出端口不一致，而不是白等 90 秒 | **失败 → 已修**（见踩坑 5） |
| 进程起来就退出 | `JAVA_BIN=/tmp/fake-java`（一个 `exit 1` 的假 java） | 尽快报 `[DIED]`，不要空等满 90 秒 | **失败 → 已修**：原来要等 90 秒，现在 1.8 秒 |
| 同名 jar 有两个进程 | 把 order 的 jar 拷成 `/tmp/yichen-order-service-dup.jar` 再起一个 | `stop-all.sh` 要两个都停 | **失败 → 已修**：原来只停第一个，第二个成孤儿 |
| jar 不存在 | 临时挪走 product 的 jar | `[SKIP]` + 退出码 1 + 提示先 `mvn install` | 通过 |
| 健康检查超时 | `HEALTH_TIMEOUT=1 start-all.sh order` | `[FAIL]` + 打印日志尾部 + 退出码 1 | 通过（日志为空时提示"进程可能起来就退出了"） |
| 依赖不可达 | `MYSQL_PORT=13307 start-all.sh` | 警告缺 MySQL，但不阻塞 | 通过 |
| 未知服务名 | `start-all.sh nosuch` | 报可选列表 + 退出码 1 | 通过 |
| 参数非法 | `HEALTH_TIMEOUT=abc start-all.sh` | 明确报错 + 退出码 1 | 通过（新增校验） |
| `.run/` 目录被删 | `rm -rf .run` 后再启动 | 自动重建并写 pid | 通过 |

补测结论：**主路径基本一次就过，出问题的几乎全在异常路径**，其中"启动窗口内重复调用"会真的把本地环境搞乱
（两个同名进程，其中一个抢不到端口、又不在 pid 文件里，`stop-all.sh` 原来的"只取第一个 pid"会让它永久残留）。

### 踩坑

- **用 `ps` 匹配命令行会误杀进程**。原来的"防误杀"是 `ps -p <pid> -o command= | grep -q <jar 名>`，
  看起来严谨，实际是子串匹配：只要某进程的命令行里恰好含 `yichen-order-service`（在项目目录里跑的
  shell、编辑器、grep 都算），就会被认作目标。补测时用一个伪造 pid 文件当场复现：无关的 `sleep` 被杀，
  真正的 order 还活着。改成只按 `jps -l` 的第二列（jar 路径）匹配——jps 只列 JVM，shell 进不来。
- **端口在监听 ≠ 服务在跑**。原来一看到端口占用就 `SKIP` 并当成"已运行"，本机 8080 被别的工程占着，
  这样会一路绿灯然后冒烟全红。现在 `SKIP` 前先请求 `/actuator/health`，只有 200 才算自己的服务，
  否则报 `[CONFLICT]` 并打印占用进程。
- **端口"能连上"和"在内核监听表里"不是一回事**。原来用 `(exec 3<>/dev/tcp/127.0.0.1/$port)` 探端口，
  在服务刚开始监听的那几秒会返回失败；于是判定链继续往下走，又拉起一个同名进程。改成 `lsof -iTCP:$port
  -sTCP:LISTEN` 直接读监听表，不再自己发起连接。
- **判定顺序要先认进程、再认端口**。只按端口判断注定会漏掉"进程已起、端口未开"的中间态。现在第一步就用
  `jps -l` 按 jar 路径找自己的进程：找到且健康→`[SKIP]`，找到但不健康→`[WAIT]`（正在启动），
  找不到且端口被占→才是 `[CONFLICT]`。
- **停止只取第一个 pid 会留孤儿**。同一个 jar 被起两次时，`jps | awk '{print $1; exit}'` 只拿到一个，
  另一个永远停不掉，还占着端口。改成列全部 pid 一起发信号，并打印"有多个进程（pid a b），一并清理"。
- **改端口后被旧进程挡住**。`GATEWAY_PORT=9999 start-all.sh gateway` 在网关已跑在 8088 时，原来的逻辑会
  走进"等健康"，白等 90 秒。现在用 `lsof -a -p <pid>` 看这个 pid 实际监听哪些端口，对不上就直接报
  `[PORT] … 与期望端口不一致`，并提示先 stop。
- **进程崩了要立刻知道**。`wait_health` 原来只会傻等到超时；现在每轮 `kill -0` 查进程还在不在，
  已经退出就报 `[DIED]` 立即返回。实测从 90 秒缩到 1.8 秒。
- **全角标点紧跟变量第五次出事**：`echo "$name：没有运行中"` 里全角冒号被当成变量名的一部分，
  报 `pid: unbound variable`。脚本里凡是 `$var` 后面跟中文标点，一律写 `${var}`，
  已用正则把两个脚本里的所有此类写法批量修掉。
- 一条命令里 `JAVA=... && nohup $JAVA ... &` 之后 `$JAVA` 是空的：`&` 让整条 `&&` 链跑在子 shell 里，
  赋值不会回到父 shell，于是变成 `nohup -Xms128m`（`illegal option -- X`）。脚本里直接写绝对路径。
- macOS 的 `nohup` + 后台作业拿到的 `$!` 就是 java 进程本身（ppid 最终变 1），不用再往下找子进程。

---

## 2026-12-09（第十一轮）：库存侧的三个隐患

钱链路走完之后回头看库存，发现一个**正在发生的资损 bug** 和两个"并发下才炸"的问题。

### 1. 同一商品多行下单：金额按 3 件算，库存只扣 1 件（已修）

复现（修复前，admin 下单 1001 两行 1 + 2）：

```
totalAmount = 1197.00   明细 [(1001, 1), (1001, 2)]
库存 74 -> 73            只扣了 1 件
```

原因：库存流水以 `(order_no, product_id, type)` 做幂等闸门，第二行撞唯一键被当成"重试"跳过。
订单侧循环不合并相同 `productId`，金额按所有行累加——**用户付 3 件的钱、只锁 1 件的货**。
超卖就是这么来的，而且日志上完全看不出异常（"库存已扣减，跳过重复请求"看起来很正常）。

修法两侧都做：

- 订单侧 `OrderService.mergeItems()`：按 `productId` 合并数量，一单一行一商品；合并后再校验 999 上限
  （否则两行 999 会绕过单行 `@Max(999)`）。
- 库存侧 `InventoryService.normalize()`：同样聚合，作为最后一道防线——别的调用方踩同一个坑时也不会扣错。

### 2. 交叉下单可能在行锁上死锁

订单 A 买 [1001, 1002]、订单 B 买 [1002, 1001]，两个事务按各自顺序拿行锁，互相等对方释放。
MySQL 会检测死锁并回滚一个，应用层看到的是普通 500，日志里只有 `Deadlock found`，很难联想到"顺序不一致"。

修法：`normalize()` 用 `TreeMap` 聚合，顺带按 `productId` 升序处理，所有事务的加锁顺序一致。

### 3. 缓存失效删得太早，可能把旧库存写回缓存

原来在事务内直接 `delete` 库存缓存。窗口是这样的：删缓存 → 另一个读请求 miss 去查库（本事务未提交，
读到旧值）→ 把旧值写回缓存 5 分钟 → 本事务提交。**缓存里挂着过期库存，比不缓存更糟**。

修法：`evictCacheAfterCommit()` 注册 `TransactionSynchronization.afterCommit`，提交后再删。
没有事务上下文时（单测、非事务调用）直接删，避免失效动作被悄悄丢掉。

### 4. 库存流水可查

新增 `GET /internal/inventory/logs/{orderNo}`，返回该订单的 `DEDUCT` / `ROLLBACK` 流水。
排查"这单到底扣了几件、回补过没有"不用再进库翻 `t_inventory_log`。

### 测试与验证

- 单测：新增 `InventoryServiceTest` 5 个用例（合并、排序、流水、事务内外缓存删除）、
  `OrderServiceMergeItemsTest` 3 个用例（合并金额/明细/库存请求、超限拒绝、不同商品不合并），
  全量 **99 个单测通过**（上一轮 91）。
- 实跑（修复后，同样的请求）：金额 1197、明细合并为 1 行 3 件、库存 74→71 扣 3 件；
  流水 `DEDUCT 3`；取消后 `ROLLBACK 3`、库存回到 74。
- `scripts/smoke.py` 新增 `[7] 库存一致性` 2 项，实跑 **26/26**（上一轮 24）。
- `verify-refund.sh` 9/9、`verify-callback.sh` 9/9 无回归。

### 踩坑

- 一条命令里 `JAVA=... && nohup $JAVA ... &` 之后再用 `$JAVA` 是空的：`&` 让整条 `&&` 链跑在子 shell 里，
  赋值没有回到父 shell，于是 `nohup -Xms128m` 报 `illegal option -- X`。启动脚本里一律写绝对路径。
- `unwrap()` 把 `Result.ok(null)` 当失败处理（data 为 null 抛兜底错误码），单测 mock 库存扣减时要返回
  带 `data` 的 `Result.ok(new InventoryDeductResponse(...))`，否则看起来像"库存不足"。
- 订单侧 `ProductDTO` 的状态是字符串 `"ON_SALE"`（`onSale()` 内部判断），不是 boolean；
  `PaymentCreateResponse` 是 `(paymentNo, payUrl, status)` 三字段。

---

## 2026-12-09（第十轮）：退款对用户可见

前面九轮把钱链路做到了"自动退得掉"，但**用户看不见**：付了钱、订单被关、退款在跑，前端点开订单只有
一个 `CANCELLED`。用户只能打客服问"我的钱呢"。这一轮补展示侧——花钱的事，用户必须自己能查到。

### 1. `OrderResponse` 增加 `refund` 字段

`refund` 复用 `com.yichen.api.dto.RefundInfoDTO`（`refundNo / status / attempts / amount / refundTime`），
订单侧不复制支付侧实体，跨服务只认快照 DTO。

### 2. `OrderService.refundOf()`：只对"可能付过钱"的订单问一次

- `PENDING_PAYMENT` → 恒为 null，不打远程调用（这是绝大多数查询，别浪费）；
- `CANCELLED` → 对应"关单后支付成功"的自动退款；
- `PAID` → 对应客服/售后退款。

退款查询包在 try/catch 里，**任何失败都降级成 null**：退款是附加展示，不能让支付服务抖动把订单详情整体打成 500。
`RefundClientFallbackFactory` 查询侧本来就在基础设施失败时返回 `Result.ok(null)`，两层兜底方向一致。

### 3. 列表刻意不查退款

`GET /api/orders` 每页 10 单，逐单调支付服务就是 N+1，页大小一放大就线性变慢。要看待退款进度是"点开某一单"的动作，
走详情接口。这个取舍写在了 `OrderResponse` 的类注释里，避免下一个人"顺手补全"把它变成 N+1。

### 4. 越权不因退款而放松

退款信息跟着订单走，权限判断仍在最前面：他人订单在查退款之前就 403，`refundClient` 一次都不会被调用（有单测钉住）。

### 测试与验证

- 单测：新增 `OrderServiceRefundViewTest`（8），全量 **91 个单测通过**（上一轮 83）。覆盖：
  - 已关闭订单带出 `REFUNDING` / `REFUNDED` 与 `refundTime`；
  - 待支付订单不发起远程调用（`never()`）；
  - 已支付订单查一次但允许为空；
  - 支付服务抛异常时订单详情照常返回、`refund` 为 null；
  - 列表页零退款调用（防 N+1 回归）；
  - 越权时先 403、不碰退款接口。
- `scripts/smoke.py` 新增 `[6] 退款对用户可见` 3 项，实跑 **24/24**（上一轮 21）：
  下单 → 支付 → 内部建退款单 → 详情见 `REQUIRED` → 执行退款 → 详情变 `REFUNDED` 且 `refundTime` 落库 → 他人访问 403。
- `scripts/verify-refund.sh` 新增第 6 节 `用户可见性`，实跑 **9/9**（上一轮 8）：
  走真实"关单后支付成功"链路，断言详情返回 `CANCELLED|REFUNDED`。
- `verify-callback.sh` 9/9 无回归。

### 踩坑

- Python 里 `default=INTERNAL_BASE` 与函数内 `global INTERNAL_BASE` 冲突（`NameError: used prior to global declaration`）：
  `global` 必须放在函数体第一行，读取才允许出现在参数默认值里。
- 内部接口不走网关（`/internal/**` 不在路由里），smoke 要直连 8205 并带 `X-Internal-Key`，
  因此新增 `--internal-base` 参数而不是复用 `--base`。

---

## 2026-12-09（第九轮）：主动查单兜底

回调是"渠道来告诉你"，它可能不来：对方重试耗尽、网络断、对方自己故障。这时我们库里一直是
`WAIT_PAY`，订单超时后还会被关掉、库存回补——**钱收了，货没发，订单还显示关闭**。这一轮补最后一道：

### 1. `PaymentQueryJob`（每 60 秒）

捞"建单超过 `stale-minutes`（默认 2 分钟）仍待支付"的支付单，调 `ChannelQueryGateway.queryPaid`
问渠道真实结果：

- 渠道没这笔交易 → 什么都不做（用户可能压根没去付）；
- 渠道已收款且**金额一致** → 复用回调那条路径（`applyChannelPaid`），条件更新保证和真回调撞车时只生效一次、只发一次事件；
- 渠道金额与支付单不一致 → 只打 ERROR 跳过，绝不给订单判已支付。

配置：`yichen.payment.query.enabled / stale-minutes / interval / batch-size / default-channel`。

### 2. `ChannelQueryGateway` 抽象

真实实现是调渠道查单接口（微信 `/pay/orderquery`、支付宝 `/trade/query`），本项目给 `MockChannelQueryGateway`：
一张内存表模拟"渠道侧商户后台"，`POST /internal/mock-channel/trades/{paymentNo}?amount=x`
相当于**用户在渠道里付了钱但没有回调**——正好用来复现最坏情况。

### 3. 和订单侧对账任务的分工

- `PaymentReconcileJob`（订单侧）：捞"建单超时仍未支付"的订单，问**支付服务**状态——它看到的是我们自己的库；
- `PaymentQueryJob`（支付侧）：问**渠道**状态——它看到的是真实世界的钱。

两者都不可省：前者处理"事件丢了但我们知道付了"，后者处理"事件丢了而且我们根本不知道付了"。
查单补成 PAID 后事件照常发出，订单侧消费时若发现订单已被关单，会自动建退款单（第六轮的链路），三件事正好闭环。

### 测试与验证

- 单测：新增 `PaymentQueryJobTest`（7），全量 **83 个单测通过**（上一轮 76）。
- `scripts/verify-query.sh` 实跑 **7/7**（支付服务以 `YICHEN_PAYMENT_QUERY_STALE_MINUTES=0`、
  `INTERVAL=15s` 启动）：
  - 渠道记收款、不发回调 → 40 秒内支付单转 PAID、渠道流水号 `MOCKQ...` 落库、订单转 PAID；
  - 渠道没付款 → 过一轮仍是 `WAIT_PAY`（不误判）；
  - 渠道金额 0.01 与支付单 399 不符 → 保持 `WAIT_PAY`（不按错金额入账）。
- 恢复默认参数后 `smoke.py` 21/21、`verify-callback.sh` 9/9、`verify-refund.sh` 8/8。

### 踩坑

- bash 里 `"... $AMOUNT（..."` 又把全角括号吃进变量名（`AMOUNT（: unbound variable`），
  统一写 `${AMOUNT}`；同理别在双引号里嵌 `$(cmd "arg")`，先算到变量再拼。
- 查单任务不能查"刚建的"支付单：`stale-minutes=0` 只用于验证，生产用默认 2 分钟，
  否则用户在收银台输密码时会被反复查单。

---

## 2026-12-09（第八轮）：关闭模拟支付入口

上一轮把回调做成了正路，但 `mock-pay` 还开着——它是**一条绕过验签、点一下就能把订单判成已支付**的路径。
本地方便，放到任何有人能访问的环境里都是资损口子。这一轮给它装开关。

### 1. 开关 `yichen.payment.mock-pay-enabled`

- 默认 `true`（本地/测试仍可一键跑通），生产置 `false`；
- 关闭后 `mock-pay` 直接返回 403 + `模拟支付入口已关闭，请通过支付渠道回调完成支付`，
  **在任何数据读写之前拒绝**，不是"读出来再判断"；
- 启动时若开关处于开启状态，打一条 WARN 提醒——避免"以为关了其实没关"。

### 2. 回归脚本两种模式都能跑

`scripts/smoke.py` 原来硬依赖 `mock-pay`，开关一关就整段红。现在：

- 先正常调 `mock-pay`；
- 若返回 403/403，自动改用带签名的渠道回调（`pay_by_callback`，用标准库 `hmac` 现算签名），
  打印 `mock-pay 已关闭，改用支付回调通道` 后继续断言同一条业务结果（订单变 PAID）。

也就是说：**支付链路在"生产模式"下同样被回归覆盖**，不是靠跳过。

### 测试与验证

- 单测：新增 `MockPayToggleTest`（2），全量 **76 个单测通过**（上一轮 74）。
- 关闭模式实跑（`YICHEN_PAYMENT_MOCK_PAY_ENABLED=false` 启动支付服务）：
  - `mock-pay` → HTTP 403，`code=403`，文案正确；
  - `scripts/verify-callback.sh` **9/9**（回调是唯一入口，且照常把订单推到 PAID）；
  - `scripts/smoke.py` **21/21**（自动切换到回调通道）。
- 恢复默认后再跑 `smoke.py` **21/21**，两种模式都绿。

### 踩坑

- `PaymentService` 是被单测直接 `new` 出来的，加构造参数会连带改一堆测试；
  用 `@Value` 字段注入 + 测试里 `ReflectionTestUtils.setField` 更省事，也更贴近"配置项"的语义。
- Mockito 的 `anyString()` **不匹配 `null`**：`mockPay` 传 `channelTradeNo=null`，
  桩要写 `any()` 否则会走成"未变更"分支，测试里表现为状态仍是 `WAIT_PAY`。

---

## 2026-12-09（第七轮）：支付回调验签

`mock-pay` 是本地点一下就支付成功，真实渠道恰恰相反：**回调是外部世界主动打进来的请求**，
没有 JWT、没有我们的会话，谁都能构造。这一轮把它做成能对外的样子。

### 1. 回调入口（`POST /api/payments/callback/{channel}`）

网关白名单放行、支付服务 `permit-paths` 放行，但安全性由**请求头签名**保证，不是"开个后门"。

处理顺序是刻意固定的：

1. 验签（含时间戳窗口 ±5 分钟），失败一律 5006；
2. 非 `SUCCESS` 状态直接确认收到，不推进（支付失败/关闭也会通知）；
3. `nonce` 去重（Redis `SET NX`，TTL 10 分钟），重复即 5008；
4. **金额核对**：与支付单金额不一致直接 5007——签名合法但金额不对，只可能是串单或被改包；
5. 条件更新 `WAIT_PAY → PAID`，成功后提交事务再发 `PAYMENT_SUCCEEDED`。

### 2. 签名协议（对方渠道要照着实现）

待签串字段顺序固定，用 `\n` 连接，金额统一两位小数：

```
channel \n paymentNo \n channelTradeNo \n amount \n status \n timestamp \n nonce
```

HMAC-SHA256 + 渠道共享密钥，十六进制小写放 `X-Pay-Signature`。金额归一是必要的：
`399.0` 和 `399.00` 直接拼串会签出两个不同结果，渠道用 BigDecimal 序列化时很容易踩。

### 3. 支付单落渠道流水号

`t_payment` 新增 `channel`、`channel_trade_no`，并加 `uk_channel_trade_no(channel, channel_trade_no)`：
同一渠道流水只能落一次，挡住渠道侧重发。`mock-pay` 记为 `MOCK_MANUAL`，便于区分"人点的"和"渠道通知的"。

### 4. 新增错误码

| 码 | 枚举 | HTTP |
| --- | --- | --- |
| 5006 | `PAYMENT_CALLBACK_INVALID` | 401 |
| 5007 | `PAYMENT_AMOUNT_MISMATCH` | 409 |
| 5008 | `PAYMENT_CALLBACK_REPLAY` | 409 |

### 测试与验证

- 单测：新增 `PaymentCallbackSignerTest`（8）、`PaymentCallbackServiceTest`（5）、
  `PaymentChannelPaidTest`（5），全量 **74 个单测通过**（上一轮 56）。
- `scripts/verify-callback.sh` 实跑 **9/9**：不带 JWT 调网关回调 → 支付单转 PAID → 订单转 PAID；
  同 nonce 重放 409/5008、新 nonce 重复通知 `duplicated=true`、坏签名 401/5006、
  金额改小 409/5007、10 分钟前旧通知 401/5006。
- `scripts/smoke.py` 21/21、`scripts/verify-refund.sh` 8/8 均无退化。

### 升级步骤

```sql
-- yichen_payment 库执行（deploy/sql/01-schema.sql 已同步）
ALTER TABLE t_payment
    ADD COLUMN channel VARCHAR(20) DEFAULT NULL COMMENT '支付渠道' AFTER pay_time,
    ADD COLUMN channel_trade_no VARCHAR(64) DEFAULT NULL COMMENT '渠道流水号' AFTER channel,
    ADD UNIQUE KEY uk_channel_trade_no (channel, channel_trade_no);
```

### 踩坑

- 网关放行了不代表能进：业务服务的 `WebSecurityAutoConfiguration` 还有一层 JWT 校验，
  必须在 `yichen.security.permit-paths` 里也放行 `/payments/callback/**`，否则网关放过去、服务返回 401。
- 回调里**先验签再解析业务**，不要用 `@RequestBody Map` 随手取值；字段缺失应该在验签之前就被
  参数校验拦下（本项目用 record + `@NotBlank`），否则验签串可能拼出 `null` 字符串。

---

## 2026-12-09（第六轮）：退款闭环

第四轮把"关单后用户才付款"识别成 ERROR 日志留人工，这是整条钱链路上最后一个真空：
钱在支付侧、货已经回补，日志一滚就没人记得。这一轮把它做成真实链路。

### 1. 退款单表 `t_refund`（yichen_payment）

状态机 `REQUIRED → REFUNDING → REFUNDED`，失败到上限转 `FAILED` 等人工。

关键约束是 `uk_order_no`：**一个订单最多一笔退款**。支付事件可能重复投递、消费端可能重放，
靠唯一键兜住比靠代码里"先查后插"可靠。

### 2. 支付侧三个内部接口（`InternalRefundController`）

- `POST /internal/refunds`：建单。校验支付单必须是 `PAID`、订单号必须与支付单一致（否则可以拿去退别人的钱）；
  已存在则复用，并发撞 `uk_order_no` 时换新事务重试。
- `POST /internal/refunds/{refundNo}/mock-refund`：执行退款。已退款直接返回（幂等），
  `FAILED` 拒绝再次执行；渠道失败累加 `attempts`，未到 3 次保持 `REFUNDING`，到 3 次置 `FAILED`。
- `GET /internal/refunds/by-order/{orderNo}`：运维排查用。

退款渠道抽成 `RefundGateway`，默认实现 `MockRefundGateway`（`yichen.refund.mock-fail-times=N`
可以让前 N 次调用失败，用来验证重试链真的能跑）。

### 3. 订单侧迟到支付改为自动建退款单

`PaymentSucceededListener` 原来只打 ERROR，现在调 `RefundClient.create(...)`。
调用失败仍只记 ERROR 不抛异常——抛了会触发 Kafka 重投，而重投解决不了"支付服务不可用"，
只会把分区堵住。正式方案应改成本地消息表 + 定时补发（已写进 `docs/architecture.md` 扩展点）。

### 4. `RefundRetryJob`

每 60 秒捞 `REQUIRED/REFUNDING` 且 `attempts < 3` 的退款单重试，单笔失败不影响整批。
`yichen.refund.retry.enabled=false` 可整体关掉，`interval`/`initial-delay` 可调。

### 5. 新增错误码

| 码 | 枚举 | HTTP |
| --- | --- | --- |
| 5003 | `REFUND_NOT_FOUND` | 404 |
| 5004 | `REFUND_STATUS_INVALID` | 409 |
| 5005 | `REFUND_FAILED` | 502 |

### 测试与验证

- 单测：新增 `RefundServiceTest`（9）、`RefundRetryJobTest`（3），全量 **56 个单测通过**（上一轮 44）。
- `scripts/verify-refund.sh` 实跑 **8/8 通过**：下单 → 取消回补 → 伪造迟到支付 → 自动建退款单 → 退款完成 → 幂等复验。
- 失败重试链单独实跑：以 `YICHEN_REFUND_MOCK_FAIL_TIMES=1` 启动支付服务，
  首次退款失败落 `attempts=1 / REFUNDING`，20 秒后定时任务重试成功转 `REFUNDED`，`refund_time` 正常写入。
- `scripts/smoke.py` 复跑 **21/21**，无退化。

### 升级步骤

```sql
-- yichen_payment 库执行（deploy/sql/01-schema.sql 已同步）
CREATE TABLE IF NOT EXISTS t_refund (...);  -- 见 schema，含 uk_refund_no / uk_order_no
```

### 踩坑

- bash 里 `"$(mysql_q "select ... where x='$VAR';")"` 这种嵌套双引号会让变量名把后面的分号吃进去，
  报 `REFUND_NO；: unbound variable`。把 SQL 结果先赋给变量再拼提示语，别在 `$( )` 里套引号。
- 订单侧拿到的 `Result` 是 record，取值是 `data()` 不是 `getData()`，编译期才发现。

---

## 2026-12-09（第五轮）：回归脚本、取消订单、死信重放、告警规则

前四轮的验证全靠手工 curl，回归成本高；业务上也还缺"用户主动取消"和"死信没人管"。这一轮把这四件事补齐。

### 1. 一键回归脚本（`scripts/smoke.py`）

只依赖 python3 标准库，按 HTTP 断言真实行为，21 项覆盖：7 个端口健康、admin/demo 登录、
错误密码 401/1002、无效令牌 401、未知路径 404、下单扣库存、支付后 3 秒内 `PAID`、
他人订单 403、普通用户查列表 403、商品不存在 404/2001、超量下单 409/3001、重复幂等键 409/4003、
取消订单并回补库存、已支付不可取消 409/4002、不能取消他人订单 403。

失败项打印实际响应体，退出码非 0，可直接接 CI。

### 2. 用户主动取消订单（功能缺口）

原来只有系统超时关单，用户没有取消入口。新增 `POST /api/orders/{orderNo}/cancel`：

- 只能取消自己的单（管理员可代操作），已支付返回 409/4002，重复取消幂等返回 `CANCELLED`。
- 关单同样走条件更新，更新 0 行按"已支付"处理，绝不回补已支付订单的库存。
- 库存回补逻辑从 job 里抽成 `OrderStockReleaseService`，超时关单和主动取消共用一份。

配套：`OrderPersistService#closeTimeout` 改名 `markCancelled`（语义不再局限于超时）。

### 3. 死信重放（`scripts/replay-dlt.sh`）

消息进 `<topic>.DLT` 之前没有任何处理手段。脚本用 `kafka-console-consumer` 读 DLT、
`kafka-console-producer` 投回原 topic，支持 `--dry-run` 和限制条数。
消费端按 eventId 幂等，重复重放不会重复入账；Kafka 不会自动清 DLT，脚本会提示这一点。

实测：往 `yichen-payment-succeeded.DLT` 放一条 `orderNo` 不存在的消息，`--dry-run` 统计 1 条，
正式重放后订单服务消费并记录 `支付事件无法推进订单，已确认消费 … code=4001`，只出现一次。

### 4. Prometheus 告警规则

`deploy/prometheus/` 之前只有抓取配置，`rule_files` 都没配。新增 `rules.yml` 并挂进 compose：

| 告警 | 条件 |
| --- | --- |
| `YichenServiceDown` | `up{job="yichen-services"} == 0`，1 分钟 |
| `YichenHttp5xxRateHigh` | 5xx 占比 > 5%，5 分钟 |
| `YichenRateLimited` | 429 速率 > 0.5/s，5 分钟 |
| `YichenJvmHeapHigh` | 堆使用率 > 85%，10 分钟 |
| `YichenOrderSlow` | 下单接口 P95 > 1s，5 分钟 |

### 测试与验证

- 单测：新增 `OrderServiceCancelTest`（5）、`OrderStockReleaseServiceTest`（3），全量 **44 个单测通过**（上一轮 36）。
- `scripts/smoke.py` 实跑 **21/21 通过**；用新取消接口清掉了 7 笔测试遗留的待支付订单。
- Prometheus 规则 5 条全部加载成功（`/api/v1/rules`）；造 5 笔下单流量后 P95 查询返回 `0.1063s`。
- 7 个服务重启后健康，主链路复测通过。

### 踩坑

- **网关会剥掉 `/api` 前缀**：Prometheus 里的 `uri` 标签是 `/orders` 不是 `/api/orders`，
  告警正则按 `/api/orders.*` 写永远匹配不到，一开始就是这样静默为空的。
- **Boot 4 默认不导出 HTTP 直方图桶**：`http_server_requests_seconds_bucket` 不存在，
  `histogram_quantile` 只能拿到 NaN。要在各服务 `management.metrics.distribution.percentiles-histogram`
  里显式打开 `http.server.requests`。
- **shell 里 `$VAR，` 会被当成变量名的一部分**：中文全角逗号紧跟变量时 bash 报
  `TOPIC: unbound variable`，必须写 `${VAR}，`。

---

## 2026-12-09（第四轮）：订单超时关单与库存回补

第三轮的对账只解决"用户付了钱、事件丢了"，剩下另一半：用户一直不付钱，订单和库存就永远挂在半空。

### 1. 待支付订单永不关闭（缺陷 → 补功能）

**修复**：新增 `OrderTimeoutCloseJob`（订单服务，60 秒一轮，批量 50），扫
`create_time` 超过 `yichen.order.timeout-minutes`（默认 15 分钟，可用 `ORDER_TIMEOUT_MINUTES` 覆盖）的
`PENDING_PAYMENT` 订单，关单并回补库存。

关单本身用条件更新 `WHERE status='PENDING_PAYMENT'`，影响 1 行才继续回补——并发或支付已经推进的单直接跳过，
不会出现"支付成功之后又被关掉"。

配套表结构：`t_order` 加 `stock_released`（库存是否已回补）、`release_attempts`（回补失败次数）
和 `idx_status_create(status, create_time)`。

### 2. 关单最容易出的资损：把已付款的订单关掉

**做法**：关单前必查一次支付服务。

- 状态是 `PAID` → 直接 `markPaid` 推进订单，不关单（顺带把关单和对账合成一步）。
- 有支付单号但查不到状态（支付服务降级返回空）→ 跳过本轮。宁可晚关，也不误关。
- 没有支付单号的订单不可能付过钱 → 直接关。

### 3. 库存回补的幂等与重试

回补走库存服务的 `/internal/inventory/rollback`，靠 `(order_no, product_id, type)` 唯一索引幂等。
这次实测正好命中：`OD202612091326492217` 下单时失败已经回滚过一次，关单再补时被流水拦住，
库存只加一次（7 单关单共 9 件，实际回补 5 件，另 2 件早前已补、2 件被幂等挡住）。

回补失败累加 `release_attempts`，由 `retryStockRelease()` 单独一轮重试；超过 5 次不再自动重试并留 ERROR 给人工。

### 4. 关单之后用户才付款（迟到支付）

`PaymentSucceededListener` 遇到 4002 时回查订单：状态是 `CANCELLED` 就打
`订单已超时关闭但收到支付成功，需要退款`，只记一次并确认消费，不进重试循环。

实测：向 `yichen-payment-succeeded` 注入一笔已关单订单的支付事件，日志出现该 ERROR，无重试。
接真实渠道前这块仍需退款接口，已写进 `architecture.md` 扩展点。

### 测试与验证

- 新增 `OrderTimeoutCloseJobTest`（6）：已付不关单、未付关单+回补、支付状态未知跳过、无支付单号直接关、
  回补失败计数、关单后单独一轮补回补。全量 **36 个单测通过**（上一轮 30）。
- 实测关单：重启后 7 笔历史待支付订单全部关闭，`status=CANCELLED, stock_released=1`，
  库存 1001 93→95、1002 42→43、1003 6→8。
- 实测安全分支：把已支付订单改回 `PENDING_PAYMENT`、`create_time` 提前 20 分钟（同时临时关掉对账任务避免它抢先），
  下一轮日志 `超时关单完成 扫描=1 关闭=0 补付=1`，订单回到 `PAID`，没有新增 ROLLBACK 流水。
- 主链路复测：下单商品 1002 库存 43→42，支付后 3 秒内 `PAID`，已关单订单查询返回 `CANCELLED`。

### 踩坑

`application.yml` 里已经有顶层 `yichen:` 键，新配置又写了一个，SnakeYAML 直接 `found duplicate key yichen`
导致订单服务起不来——同一文件里加配置要并到已有块下面。

---

## 2026-12-09（第三轮）：消息可靠性与网关限流

### 1. 网关限流只有配置、没有规则（缺陷）

`spring.cloud.sentinel.scg.fallback` 配了 429 兜底，但没有任何 `GatewayFlowRule`，
实际完全不限流——README 里的"限流"是空头支票。

**修复**：新增 `yichen-platform/yichen-gateway/.../config/GatewayRateLimitConfiguration.java`，
启动时加载路由级规则（auth 10 QPS、order 50、payment 30）。实测 30 并发打登录接口：
18 个 401 + 12 个 429，429 响应体 `{"code":429,"message":"触发网关限流，请稍后重试"}`。

### 2. 支付事件在事务内发送（双写不一致）

`PaymentService#mockPay` 整个方法带 `@Transactional`，事件在提交前就发出去了：
事务回滚时订单已被置为 PAID，支付单却还是 WAIT_PAY。

**修复**：拆出 `PaymentPersistService`（只做短事务），`mockPay` 不再带事务，
条件更新成功提交后才发事件；顺带把"读写两次"改成
`UPDATE ... WHERE status='WAIT_PAY'`，并发回调只有一个能成功，事件也只发一次。

### 3. 并发建支付单会多插一行 / 返回 500（缺陷）

同一订单 4 个并发建单请求，原来会插多行待支付单，或有一个请求 500"系统繁忙"。

**修复**：

- `deploy/sql/01-schema.sql`：`t_payment` 由 `KEY idx_order_no` 改为 `UNIQUE KEY uk_order_status(order_no, status)`。
- `PaymentPersistService#createOrReuse` 不再在事务内吞掉 `DuplicateKeyException`（同事务回查可能读不到对方未提交的行），
  改由 `PaymentService#create` 在新事务里重试最多 3 次。
- 实测 4 并发 → 全部返回同一个 `paymentNo`，库里只落一行。

### 4. 消费失败没有重试策略，毒消息会反复重投（缺陷）

`PaymentSucceededListener` 里业务异常（订单不存在 4001、状态非法 4002）会一路抛给 Spring Kafka，
默认重试 9 次后跳过，日志里全是重复堆栈，消息还会被静默丢弃。

**修复**：

- 新增 `yichen-order-service/.../config/KafkaConsumerConfiguration.java`：`DefaultErrorHandler` +
  `DeadLetterPublishingRecoverer`，固定间隔重试 2 次后投递 `<topic>.DLT`。
- `PaymentSucceededListener` 捕获 `BizException`：记 error 日志、写消费标记、确认消费，不参与重试。
- 实测：往 `yichen-payment-succeeded` 注入一条 `orderNo` 不存在的消息，日志只出现 1 次
  `支付事件无法推进订单，已确认消费 … code=4001`，没有重试风暴。

### 5. 事件丢了就永远停在待支付（缺陷 → 补功能）

Kafka 抖动或消息进 DLT 后，订单会一直挂在 `PENDING_PAYMENT`，没有任何兜底。

**修复**：新增 `PaymentReconcileJob`（订单服务，`@EnableScheduling`）每 60 秒扫一批
"已建支付单、超过 2 分钟仍未支付"的订单，按订单号查询支付服务真实状态，已支付则补 `markPaid`。
配套新增 `PaymentClient#getByOrderNo`、`/internal/payments/by-order/{orderNo}`、
`PaymentInfoDTO`；降级工厂里这个查询返回空（对账跳过本轮，不抛异常）。

实测：把已支付订单手工改回 `PENDING_PAYMENT` 并改老 `create_time`，50 秒内被对账任务补齐为 `PAID`，
日志 `对账补偿：支付成功事件缺失，订单状态已补齐`。

### 6. `markPaid` 读后写

`OrderPersistService#markPaid` 原来是"查状态 → 改状态"，并发消费可能双写。
改为 `UPDATE ... WHERE status='PENDING_PAYMENT'`，受影响行数为 0 再回查区分"已支付/状态非法/订单不存在"。

### 测试与验证

- 新增 `PaymentPersistServiceTest`（4）、`PaymentServiceTest`（2）、`OrderPersistServiceTest`（3）、
  `PaymentReconcileJobTest`（3），全量 **30 个单测通过**（上一轮 25）。
- 主链路复测：下单库存 44→42、支付后 3 秒内 `PAID`、支付单 `payTime` 正常。

---

## 2026-12-09（第二轮）：错误契约与降级语义

### 1. 全站错误响应统一为 HTTP 200（缺陷）

**现象**：`POST /api/auth/refresh` 用无效令牌、`PUT /users/{otherId}` 越权，HTTP 状态都是 200，真实语义藏在
body 的 `code` 里。网关、Prometheus、客户端、浏览器都把这当成成功。

**修复**：

- `yichen-common/yichen-common-core/.../enums/ErrorCode.java`：新增 `getHttpStatus()`，4xx/5xx 段直接沿用，
  业务码按语义映射（1001/2001/3002/4001/5001 → 404，1002/1003 → 401，其余冲突类 → 409）。
- `yichen-common/yichen-common-web/.../exception/GlobalExceptionHandler.java`：所有分支改返回
  `ResponseEntity<Result<Void>>`，状态码取自错误码；响应体结构不变，前端仍按 `code` 分支。

### 2. Feign 把业务码压成 400（缺陷）

**现象**：改成真实状态码后，库存不足 3001 经 Feign 变成 `400 请求参数不合法`——`FeignErrorDecoder` 原实现
把 4xx 一律 `mapStatus` 成 400，丢弃了响应体里的 `code`。

**修复**：`yichen-common/yichen-common-openfeign/.../decoder/FeignErrorDecoder.java`
优先解析 body 的 `code` 并保留 `message`；body 为空时按 HTTP 状态兜底，兜底文案取错误码自带文案，
不再出现"401 却提示请求参数不合法"。

### 3. 熔断降级把业务错误也降级了（缺陷）

**现象**：`fallbackFactory` 拿到的是包装异常，原实现无差别抛"服务暂不可用"，
导致库存不足这类业务结论被 503 覆盖。

**修复**：

- 新增 `yichen-common/yichen-common-core/.../exception/BizExceptions.java`：`find(Throwable)` 沿 cause 链找
  `BizException`，`isBusiness(Throwable)` 判断是否为业务码（≥1000）。
- `yichen-api/.../client/InventoryClientFallbackFactory.java`、`PaymentClientFallbackFactory.java`、
  `ProductClientFallbackFactory.java`：只有基础设施失败才降级；业务错误原样上抛。

### 4. 未知路径被兜底成 500（缺陷）

`POST /api/payments/{no}/pay`（真实路径是 `/mock-pay`）返回 `500 系统繁忙`。现在
`GlobalExceptionHandler` 单独处理 `NoResourceFoundException` / `NoHandlerFoundException` → `404 请求的接口不存在`。

### 5. 补偿回滚会掩盖原始异常（缺陷）

`yichen-services/yichen-order-service/.../service/OrderService.java`：下单后续步骤失败时调用
`inventoryClient.rollback()`，回滚自身再失败会把真正的失败原因顶掉。现在回滚包 try/catch，
失败只记 error 日志（含 orderNo 与 items，便于补偿任务介入）。

### 6. 登录失败提示被下游细节污染

`yichen-platform/yichen-auth/.../service/AuthService.java`：Feign 现在会直接抛业务异常，
登录入口统一收敛成"用户名或密码错误"，只有账号禁用/不存在原样透出，避免暴露内部错误码。

### 测试与验证

- 新增 `FeignErrorDecoderTest`（业务码保留、空 body 兜底、5xx 映射）4 个用例；
  新增 `BizExceptionsTest`（cause 链查找、业务码判定）3 个用例；`yichen-common-openfeign/pom.xml` 加测试依赖。
- 全量 **25 个单测通过**（上一轮 18）。
- 实跑：错误密码 401/1002、无效刷新令牌 401、越权 403、重复注册 409/1004、弱密码 400、
  超量下单 409/3001、商品不存在 404/2001、下架商品 409/2002、幂等键重复 409/4003、
  未知路径 404、停库存服务下单 503"库存服务暂不可用"。

**已知小坑**：下游返回 401 时 Feign 侧读到的是空 body（404/409 正常带体），解码器因此走状态兜底，
登录链路另在 `AuthService` 里收敛提示，语义不受影响。

---

## 2026-12-09（第一轮）：一致性与越权

### 1. 库存回滚不幂等（缺陷）

**现象**：`InventoryService.rollback()` 是增量回补，Feign 超时重试或重复调用会把库存加两次；
且不校验是否存在对应的扣减流水，理论上可被伪造回补。

**修复**：

- `yichen-services/yichen-inventory-service/.../service/InventoryService.java`：改为"流水先行"——
  `tryRecordFlow(orderNo, item, type)` 先插 `t_inventory_log`，靠唯一索引做闸门，捕获
  `DuplicateKeyException` 即视为已处理；`rollback()` 先 `hasDeductFlow()` 校验必须有 DEDUCT 流水，
  再写 ROLLBACK 流水，两条都过才 `increaseOne`；`deduct()` 同样先记 DEDUCT 流水，超时重试不会双扣。
- `deploy/sql/01-schema.sql`：`t_inventory_log` 由 `idx_order_no` 改为
  `UNIQUE KEY uk_order_product_type (order_no, product_id, type)`。
- `InventoryServiceTest` 由 2 个用例扩到 5 个（重复扣减跳过、重复回滚只生效一次、无扣减流水不回补）。
- 老库升级 SQL 见 README「已有库升级要补唯一索引」。

### 2. 用户资料越权（IDOR，缺陷）

`UserService.getById/update` 无归属校验，任何登录用户可查看/修改他人资料（含手机号、邮箱）。

**修复**：`yichen-services/yichen-user-service/.../service/UserService.java` 增加
`requireSelfOrAdmin(targetId, action)`，在查看与修改入口调用，管理员不受限；
新增 `UserServiceTest` 3 个用例（改他人 403、查他人 403、管理员查他人 200）。

### 3. 新用户无法注册（缺陷）

网关白名单只有 `/api/auth/login`、`/api/auth/refresh`，而服务侧已放行 `/users/register`，
导致 `POST /api/users/register` 经网关永远 401。

**修复**：`yichen-platform/yichen-gateway/.../config/GatewaySecurityConfiguration.java` 增加
`POST /api/users/register`（含 `/actuator/prometheus`）白名单项。

### 4. compose 端口与本地环境冲突

`docker compose start` 因 `127.0.0.1:3306 already allocated` 失败（本机已有 `yichen-mall-mysql`）。
不删用户容器，改为端口参数化：`${MYSQL_PORT:-3306}`、`${REDIS_PORT:-6379}`、`${NACOS_PORT:-8848}`、
`${KAFKA_PORT:-29092}`，默认值不变，需要时用环境变量顶掉。

### 验证

- 回滚幂等：同订单连续调用回滚两次，库存只加一次，流水 DEDUCT×1 + ROLLBACK×1；
  伪造回滚（无 DEDUCT 流水）库存不动。
- 权限：demo 改/查 admin → 403，改自己 → 200，admin 查 demo → 200。
- 注册：新账号可注册、可登录；重复注册 1004；弱密码 400。

---

## 2026-12-08（骨架搭建）

17 个模块一次性落地并跑通全链路，关键取舍记录在 `docs/architecture.md`：

- 版本矩阵锁定 Boot 4.0.10 / Cloud 2025.1.5 / SCA 2025.1.0.0，避开三方组件错位。
- 一致性用"短事务 + 同步补偿 + Kafka 事件最终一致"，不引 Seata。
- 踩坑：Nacos 3.x 必须配 `NACOS_AUTH_TOKEN`；初始化 SQL 必须 `SET NAMES utf8mb4`；
  Kafka 生产者要设 `max.block.ms` 否则拖死下单；Boot 4 的 tracing 必须引 `spring-boot-starter-zipkin`；
  Gateway 5.x 换了坐标与配置前缀。
