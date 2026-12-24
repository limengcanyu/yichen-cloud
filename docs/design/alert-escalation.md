
## 实测才知道的三件事

设计时以为"恢复"就是往 AM 推一条过期的 `endsAt`，"再响一次"就是再推一遍同一条。
真跑起来三处都不成立，解法跟着改了：

1. **AM 不会把 active 的告警改回 resolved**。POST 过去的 `endsAt` 返回 200，
   但条目仍是 `active`、`endsAt` 还是原来那个未来时刻。要造恢复，只能给它一个短的
   `endsAt`，等它自己到点——所以 C1 用 `ttl_minutes=0.1` 造"到点恢复"，
   `am_resolve()` 整段删掉。
2. **resolved 之后还要挂 1 分钟**（AM 的 `global.resolve_timeout`）才从
   `/api/v2/alerts` 消失。这期间推同 fingerprint 的新告警进不来，C2 必须先等它真消失。
3. **同 fingerprint 重新推入保留旧 `startsAt`**，只更新 `endsAt`。所以用例的
   instance 每轮都要唯一：否则第二遍跑出来的升级，会被适配器按"status + alertname +
   startsAt"判成同一页去重跳过，C2 假红一次。

这三条都不是本轮的实现能绕开的，是 AM 的语义。它们也解释了为什么"升级"必须由
外部进程做：AM 自己既没有"多久了"的概念，也不接受把一条正在响的告警收回去。

## 认下的一条噪音边界

升级走 `?channel=dingtalk`，打不通时每 15 秒重试一次，没有退避。理由是这条链上
"少发一次"的代价远大于"多发几次"；真要压噪声，应该压的是升级阈值，而不是重试间隔。
