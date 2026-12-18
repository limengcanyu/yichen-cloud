# 分组键：一次故障一页

## 问题

`deploy/alertmanager/alertmanager.yml` 原来的分组键是：

```yaml
group_by: [alertname, instance]
```

看起来合理——"按规则名 + 实例分组"。但仓库里 19 条规则的形状只有两种：

| 规则 | 表达式形状 | 带 instance | 带 application |
| --- | --- | --- | --- |
| `YichenServiceDown` | `up{job="yichen-services"} == 0` | 是 | 否 |
| 其余 18 条 | `sum by (application) (...)` / `max by (application) (...)` | 否 | 是 |

也就是说，18 条规则**根本没有 `instance` 标签**，第二个分组键恒为空。
`group_by: [alertname, instance]` 对这些规则等价于 `group_by: [alertname]`：
同一类问题出现在两个服务上，会被塞进同一页。

一页里混着「order-service 5xx」和「payment-service 5xx」，值夜的人要自己挑哪条跟自己有关；
而 `uri` 不在分组键里，反而是对的——同一个服务的两个接口合在一页，说明的是同一件事。

## 验证方式（不依赖 Prometheus 真的算出来）

分组是 Alertmanager 的行为，不必等规则 firing。`scripts/verify-alert-grouping.py` 直接往
`POST /api/v2/alerts` 塞探针（带 `probe: case-x` 标签便于识别），再看 9099 上的接收端收到了几页：

| 项 | 场景 | 期望 |
| --- | --- | --- |
| B | 同一服务、同一条规则、两个接口 | 一页 2 条（`uri` 不参与分组） |
| C | 同一条规则、两个服务 | 两页各 1 条 |
| D | 同一个服务、两条规则 | 两页（不同信号不揉在一起） |
| E | 收到的每条告警 | 都有非空 `application` |
| F | 探针到期后 | `GET /api/v2/alerts` 里查不到，不污染后面的步骤 |

探针用独立的 alertname（`YichenProbeGroup*`）：如果沿用真实规则名，三组探针会落进同一个
分组键，分不清是谁多出来的页。分组引擎只读 `group_by` 里那几个标签，形状一致就够了；
真实规则名的推送由 `verify-http5xx-by-uri.py` 的 G 项覆盖。

## 结论

```yaml
group_by: [alertname, application, instance]
```

- `alertname`：不同规则不揉（5xx 占比 vs 按接口定位是两种信号，合并会丢掉"是哪一条）
- `application`：不同服务必须分开——这是原来缺的那一个
- `instance`：留给 `YichenServiceDown`（它有 `instance`、没有 `application`），
  多带一个对聚合类规则恒空的键，代价只是空字符串

## 判断"几页"的两个坑

1. **不要把 POST 次数当页数**：`group_interval: 30s` 会把还没解除的组重复推一遍，
   同一页出现三次很常见。脚本按"页里那几条告警的标签"去重。
2. **探针不能生成重复告警**：第一版用 `applications × alertnames` 的笛卡尔积又拿 application
   的下标去挑 `uri`，结果"两个接口"只生成了一条告警，Alertmanager 按指纹去重后只剩一条，
   断言把"本来就只有一条"读成"没合并"。两个维度都要逐条写出来。

## 取舍

一次故障触发两条规则（例如 5xx 占比 + 按接口定位）仍然是两页。这是故意的：
合并之后一页里看不出是哪条规则在说事，而且两条规则的 `for`、窗口、阈值都不同，
合成一页反而掩盖了"其中一条先响"。要压缩噪声应该调规则，不是在分组键上做减法。
