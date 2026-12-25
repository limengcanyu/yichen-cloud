# 心跳是谁的：验证脚本不许只按 alertname 认领

第一百三十七轮本机按 CI 次序预跑 44 → 45 → 46 时，`verify-alert-watchdog.py` 的 `C2`
红了一次，报"落后 `[49.7, 1798161189.0]` 秒"。17.98 亿秒不是网络问题，是**认错了人**。

## 现象

`/tmp/yichen-watchdog.jsonl` 里并排躺着两种记录：

| 收到时刻 | description | 被 `BEAT_NUM` 抠出的时刻 |
| --- | --- | --- |
| 09:14:58 | 评估时刻 `1.798161138336e+09`——这个数字不往前走… | 1798161138.336 ✅ |
| 09:15:10 | verify-alert-escalation 的 **f1** 号探针 | 1.0 ❌ |

`lag = 收到时刻 − 注解时刻 = 1798161189.0`。差得离谱，但脚本只报了"不新鲜"，没报
"这不是我的心跳"——因为它的判据里根本没有"我的"这个概念。

## 根因链

1. 135 的反证探针需要一个**真告警**走升级逻辑，所以它用的是真名 `YichenWatchdog`，
   instance 是 `escalation-probe-f1-<RUN>:9999`。
2. Alertmanager 的子路由 `match: alertname="YichenWatchdog"` → receiver `watchdog` →
   `:9101/alert`。**路由不看 instance**，探针照样被送进心跳落盘口。
3. `verify-alert-watchdog.py` 起一个落盘接收端坐在 9101，把收到的每条 `YichenWatchdog`
   都当自己的心跳。
4. `BEAT_NUM` 是"从 description 里抠第一个数字"，探针描述里的"f1 号"就成了 `1.0`。

## 两类危害

| 方向 | 怎么发生 | 后果 |
| --- | --- | --- |
| 假红 | 别人造的记录描述里带个小数字 | 跑了半天 C2 红，去查 Prometheus 才发现上游好好的 |
| 假绿（更糟） | 别人造的是**新鲜**记录 | Prometheus 自己的心跳冻住了，C2 却靠别人的心跳通过 |

假绿这一条和 136 抓出的是同一个病：**判据宽到"有就行"，就永远红不了**。136 的修法是
收窄到"startsAt 不早于 kill 时刻"；这一轮的修法是收窄到"instance 必须是 Prometheus 自己"。

同族的另外两处也一起收窄：

| 判据 | 之前 | 问题 |
| --- | --- | --- |
| `B2 AM 里有心跳` | `alertname="YichenWatchdog"` 有条就过 | 规则没加载、探针却挂着 → 假绿 |
| `C2 心跳新鲜` | 落盘里所有同名记录都算 | 见上 |

## 判据

**心跳的身份 = `(alertname, 没有 instance)`。**

第一版设计写的是"`instance` 必须等于 `up{job="prometheus"}` 的 `metric.instance`"，跑起来
立刻红了：`B2 AM 里有心跳 — AM 里同名 1 条，没有一条来自 instance=localhost:9090（实际
instance：['-']）`。真实心跳的 labels 是

```
alertname=YichenWatchdog  application=yichen-monitoring  bot=false  severity=none
```

**没有 instance。** 因为它的 expr 是 `timestamp(vector(1))`——`vector(1)` 是个没有标签的
瞬时向量，`timestamp()` 不改标签，所以这条告警天生不带 instance。而探针（135 的 f1、
deadman / guard-liveness 灌的假心跳）都是**手写 labels**，探针带 instance、假心跳不带。

于是判据从"等于某个 instance"变成"**没有 instance**"：

| 记录 | labels 里的 instance | 认不认 |
| --- | --- | --- |
| Prometheus 真规则发的 | 无 | 认 |
| deadman / guard-liveness 灌的 | 无 | 认（它们就是要冒充心跳） |
| 135 的升级探针 | `escalation-probe-f1-…:9999` | **不认** |

第二个维度是**时间窗 `since`**：接收端起好、落盘清空之后记一个时刻，只认这之后收到的记录。
清空是顺手做的，判据不依赖它——**清场掩盖不了运行期间别人写进来的东西**，这一点是本轮
和 137 的分界：137 之前遇到污染是"重启 AM + 删文件"，那是在别人家的地上扫地。

### 两层：路由不再往这条路上送，脚本也不靠路由自觉

光靠脚本过滤，等于"每个读心跳的人都得记得加这一条"。所以 AM 的心跳路由同时收窄：

```yaml
- matchers: ['alertname="YichenWatchdog"', 'instance=""']
```

`instance=""` 在 Alertmanager 里是"标签不存在或为空"，只要被 `vector(1)` 产出的那条能过，
带 instance 的探针就**根本不会到达 :9101**。实测（起临时 sink 在 9101）：

| POST 到 AM 的告警 | 9101 收到 |
| --- | --- |
| `alertname=YichenWatchdog` + `instance=route-probe-inst:9999` | **0 条** |
| `alertname=YichenWatchdog`，无 instance | **1 条** |

脚本里那层过滤仍然保留：路由是配置，随时可能被人改回去；脚本是自己那一份判据，两处都在
才叫纵深。

## 为什么不用 generatorURL

假心跳（deadman / guard-liveness 灌的那两条）确实带 `generatorURL: verify-alert-…`，
但**真心跳**的 generatorURL 是 Prometheus 的 `/graph` 链接，两个方向都不稳定：
脚本升级时字符串会变，Prometheus 换版本时 URL 形状也会变。`instance` 的有无是
Prometheus 的规则形状直接决定的（`vector(1)` 不带标签），比字符串匹配稳。

## 反证设计

一次只改一个组件，但判据收窄后必须能**反向证明它会红**，否则等于把"永远绿"写进去：

| 编号 | 动作 | 期望 |
| --- | --- | --- |
| 反证 A | 脚本跑着的时候，往落盘文件追加 12 条"135 形状"的假心跳（instance `escalation-probe-f1-inject:9999`，描述里写"f1 号探针"） | **仍然 12 / 12**——带 instance 的记录被排除，日志里能数出"排除了 12 条" |
| 反证 B | 追加 12 条**不带 instance**、但注解时刻是 `0` 的心跳（模拟上游冻住/解析坏） | **C2 必须红**（`落后 [1798175137.0, 1798175139.0] 秒`，11 / 12）——证明收窄的是"谁"，不是"新不新鲜" |
| 反证 C | 用 `--blind-identity` 跑（退回只按 alertname，等于旧行为）+ 同一条 A | **C2 必须红**（`落后 [1798175407.0, 1798175409.0] 秒`，10 / 12）——同一条假记录，旧判据就会中招 |

反证 C 是这一轮真正的"红证"：它证明 A 的绿不是"判据松到不会红"，而是"那条记录本来就不该算"。

反证 B 第一版也没验成：注入器给 frozen 那条**也带了 `instance: localhost:9090`**，
被新判据挡掉，于是 C2 绿、11 / 11。是的——**反证本身也会被自己的判据挡掉**。改注入器
（frozen 不带 instance）之后 C2 才红。这条教训和 137"反证 A 第一次没验成"是同一类：
反证失败时先问"我的反证到底进了没"，而不是"判据是不是太松"。

## 认下的边界

- **规则形状一变，判据要跟着改**：哪天把心跳改成按 target 展开（`timestamp(vector(1)) by
  (instance)`），真心跳就会带 instance，这条判据会全红。这是有意的——它逼人重新想一遍
  "谁的心跳"。
- **只覆盖"认心跳"的三条判据**（B2 / C1 / C2）。deadman 和 guard-liveness 里对
  `YichenWatchdogGuardDown` 的"AM 里查不到"判据是**不存在性**判据，被污染只会假红不会
  假绿，这一轮不动，留给下一轮统一。
- **落盘文件仍是固定路径**（`/tmp/yichen-watchdog.jsonl`）。靠"不带 instance" + since 认领，

  不靠文件名隔离；真要并行跑两个 watchdog，还得加 `--beat-out` 区分。
