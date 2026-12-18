# 计数器加了三轮，还是没有告警去读它

## 现象

`InventoryReconcileJob.runs` 的注释写得很清楚：

> 第七十九轮才加这个：原来只有"补到了东西"才打日志，于是"任务在跑但没孤儿"和
> "任务根本没跑"在日志上完全一样——inventory 少写了一个 `@EnableScheduling`，
> 对账五十六分钟一次没执行，日志里安安静静，没有任何东西能发现。**计数器就是给这种情况用的。**

但这条计数器至今只被 CI 里的 `verify-reconcile-schedule.py` 读过，`rules.yml` 里没有任何
一条规则引用它。也就是说：那个坑在本地开发/线上仍然是敞开的——CI 每次跑都会发现，
而真实环境里没人每 20 分钟看一次 CI。

顺手把线上 25 个 `yichen_*` 指标和规则做了一次反向清点：只有 10 个被规则引用，
剩下 15 个里有两个是真正的盲区：

| 指标 | 谁在看 | 该谁看 |
| --- | --- | --- |
| `yichen_inventory_reconcile_runs_total` | 只有 CI 脚本 | 告警：对账停了库存会漂移 |
| `yichen_order_stock_release_pending` | 没人 | 告警：回补重试停了，`stuck` 永远是 0 |

## 为什么 `stuck` 救不了场

`YichenStockReleaseStuck` 统计的是"重试到顶（attempts ≥ 5）"的单。如果**重试任务自己停了**，
`attempts` 根本不涨，`stuck` 永远保持 0——最该报警的场景恰好是瞎的。

这跟第八十七轮 outbox 的 `DEAD` / `pending` 是同一个形状：终态指标只在"流程还活着、只是失败了"
时才有值；流程本身停摆时，只有"积压/进度"类指标会动。

## 两条规则

```yaml
- alert: YichenReconcileStalled
  expr: sum by (application) (increase(yichen_inventory_reconcile_runs_total[30m])) == 0
  for: 15m

- alert: YichenStockReleaseBacklog
  expr: max by (application) (yichen_order_stock_release_pending) > 0
  for: 15m
```

`runs_total` 每轮无条件自增（含空轮），所以"30 分钟不涨"只可能是没在跑：`@EnableScheduling` 漏了、
调度池被占满、或者每轮都抛异常。

## 窗口必须比节拍宽得多

对账默认 600 秒一轮。窗口 30 分钟 = 3 轮，`for: 15m` 再等 1.5 轮：

- 停摆后 **约 45 分钟**报警。比"永远不报"好，但不算快——如果将来要缩短，正确做法是让 job 暴露
  `yichen_inventory_reconcile_last_success_timestamp`，用 `time() - last_success > 3×interval` 判，
  而不是把 `increase` 的窗口压到比节拍还窄（那样每两轮之间都会为 0，变成周期性误报）。
- 如果环境把 `RECONCILE_INTERVAL` 调到 15 分钟以上，30 分钟窗口只容得下 1~2 轮，一次正常抖动
  就会误报。这一点交给脚本的 C 项守着，不指望人记住。

## 验证脚本的 5 项

`scripts/verify-scheduler-alerts.py`：

| 项 | 断言 | 守什么 |
| --- | --- | --- |
| A | 两组规则在 Prometheus 进程里已加载 | 改完文件忘了 `kill -HUP` |
| B | `increase(...[30m]) ≥ 1` | 规则读的序列是活的，不是一条永远为 0 的死序列 |
| C | `30m / interval ≥ 3` | 窗口与节拍匹配，否则抖动即误报 |
| D | `pending` 指标存在且当前为 0 | 反误报基线 |
| E | 组内引用的指标名在线上存在 | 改名后静默失明——promtool 不会拦这个 |

C 项的节拍从容器声明里读（`docker inspect .Config.Env` 的 `RECONCILE_INTERVAL`），不是读代码默认值，
因为 Compose 会把本地默认改成 600s、CI 改成 120s。

## 负向验证（两个方向）

1. 改坏指标名：`sed 's/runs_total/runs_total_v2/'` 后 `RULES=/tmp/rules-broken.yml` 跑，
   只有 E 红，信息是"规则引用的指标在线上不存在"。
2. 把节拍调到 1800s（`RECONCILE_INTERVAL=1800s` 重建 inventory），只有 C 红：
   "30m 窗口只容得下 1.0 轮"。这一步是拿真实容器验的，不是造参数。

## 顺手记一个 promtool 的边界

`increase(x[30m])` 的区间是**左开** `(t-30m, t]`。写用例时我按闭区间算，认为第 45 分钟窗口里
还留着第 15 分钟那个采样点（increase=1），于是把"不该报"的时刻写成了 45m；实际 45m 时左端点
被排除、窗口内已经全是平值，规则从 45m 开始 pending、60m 转 firing，用例直接红了。
差一分钟看着像小事，但这类"我以为在窗口里"的错误正好会把误报窗口算错。
