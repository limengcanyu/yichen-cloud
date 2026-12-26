# 看门人的尺子得自己带：校准源不能只有被它保护的那个

142 给 guard 补了 `gap < -5` 的下界，143 让验证脚本量出了两机钟差（本机 +0.007 秒）。两轮之间
留着一个没解决的问题：**guard 那个 5 秒是拍的**——它不知道两机差多少，只知道"差太多要喊"。

## 现象：guard 手里没有尺子

`watchdog-guard.py` 的参数里没有任何 Prometheus 地址：

```
--port --bind --max-gap --clock-slack --grace --interval --forward --naive
```

它只会把心跳里的评估时刻和自己的 `now` 相减。于是出现两个后果：

| 情形 | guard 的判断 | 实际 |
| --- | --- | --- |
| 两机差 +40 秒（对方快） | `gap` 少 40 秒，永远判 ok | 链路真断也不喊 |
| 两机差 −40 秒（对方慢） | `gap` 多 40 秒 | 正常态就喊"断了"，喊狼来了 |

142 的下界只挡住"未来时刻"这一个极端，量级完全不知道。

## 更麻烦的：校准源就是它要保护的那一个

能量出钟差的只有 Prometheus 的 `time()`（143 实测往返中点后 +0.007 / +0.000 / +0.001 秒）。
可 guard 存在的全部意义是 **Prometheus 死了、链路断了的时候谁去喊人**：

```
Prometheus → Alertmanager → guard → 群
```

让 guard 依赖 Prometheus 来校准，等于给看门人配一把"门锁着才拿得到"的尺子。
Prometheus 停掉那一刻，正是 `gap` 最需要准确的时候，而校准恰好读不到了。

这是这一轮真正的题目：**校准必须能退化，而且退化本身要能看见。**

## 判据

1. guard 加 `--prom`（默认 `http://127.0.0.1:9090`）与 `--calibrate-interval`（默认 60 秒）：
   启动量一次，之后每 60 秒量一次，`gap = now - anchor - SKEW`。
2. 量不到（Prometheus 不可达）：**保留上一次的值**，记下 `calibratedAt`，不静默——
   `/status` 的 note 与 `/metrics` 都要打出"校准 N 秒未更新"。
3. `now - calibratedAt > --calibrate-stale`（默认 300 秒）→ **判 alarm**：
   "校准 N 秒没更新，判据已经不知道两台机器差多少"。和 142 / 143 同一个立场：
   判不了就说判不了，不装成正常。
4. `--naive` 模式不校准（它用本机时刻，两端同源，本来就没有跨机器减法）。

## 反证

| 编号 | 做法 | 期望 |
| --- | --- | --- |
| 主路 | 起 guard 指向真实 Prometheus，灌正常心跳 | ok，`/status` 打出实测钟差（约 +0.00x 秒） |
| A | `--inject-skew 40`（假装对方快 40 秒） | 一条真实落后 100 秒的心跳被判成 60 秒——**若反向注入 −40 秒则判 alarm**，证明校准真的进了判据 |
| B | `--blind-calibrate`（退回"不校准"的老行为） | 同样的心跳判成 100 秒（ok），说明 A 的差别来自校准 |
| C | 校准源停掉（`docker pause` Prometheus） | note 出现"校准 N 秒未更新"；`--calibrate-stale 20` 时 20 秒后判 alarm |

C 是这一轮的重点：**Prometheus 一停，guard 不会假装自己还知道钟差。**

## 边界

- **不替代 NTP**：只让判据知道前提，不改系统时间。
- **校准值不持久化**：guard 重启后重新量；量不到就 `SKEW=0` + 明确提示，不读上一次进程的残留。
- **只校准 guard 这一环**：sink 与本机同源、AM 不做秒级判断，不推而广之。
- **`--calibrate-interval` 不能太短**：Prometheus 的 HTTP 接口不是为高频探测设计的，
  60 秒一次的代价可以忽略，但每拍都问会变成它对 guard 的压力。
