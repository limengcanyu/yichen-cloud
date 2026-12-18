# 让一条告警在真实环境真响一次

## 问题

第九十一轮加的 `YichenHttp5xxByUri`，当时的证据只有 promtool：输入序列、算术、`for` 到期，
全都对。但它要回答的是"哪个接口在报 5xx"，答案来自 `uri` 标签——这个标签在 promtool 里是我自己写的，
在真实环境里是不是路由模板、网关侧那条 `UNKNOWN` 会不会一起响，一件都没验过。

这类"纸面正确"的告警有个共同弱点：**标签错了不会让任何测试变红，只会让人在真出事时打不开正确的页面。**

## 用什么造 5xx

不想为了测告警去改代码。现成的通路是下单响应预算（第七十四轮）：把 Nacos 里的
`yichen.order.create-budget` 改成 `1ms`，下单会在扣库存之前主动 503。

实测这条通路的标签形态（脚本的 C 项就是在固化这个观察）：

| 位置 | 序列 | 说明 |
| --- | --- | --- |
| order-service | `uri="/orders"` | 处理器已经匹配，URI 模板可用 |
| gateway | `uri="UNKNOWN"` | 把下游 503 原样回给客户端时，路由模板没落地 |

所以规则刻意写成 `uri!="UNKNOWN"`。理由和第八十九轮 429 那条一样：**没有身份就不报警**——
`UNKNOWN` 说不出接口，只会让同一次故障多叫一遍，它的总量交给 `YichenHttp5xxRateHigh`。
这条取舍不是想出来的，是先跑出两条序列、看到 64 vs 64 才定下来的。

## 为什么要"慢性打"而不是"瞬间打满"

`rate[2m] > 0.2` 需要两分钟窗口里至少 24 个失败，`for: 1m` 再等一分钟才 firing。
瞬间打 100 个 5xx 之后立刻停手，rate 会随窗口滑走迅速掉到阈值以下，规则永远停在 pending——
**测试会以"没响"的方式失败，而人容易误判成"规则没写对"**。

所以脚本每 2.5 秒打一单（24 单/分钟 = 0.4/秒），一直打到 firing 或 8 分钟超时。
顺带避开网关 20 QPS 的上限：打太快会有一半变成 429，根本进不了 order 的 503 计数。

## 七项各自证明什么

| 项 | 证明的事 |
| --- | --- |
| A | 基线取得到（计数可能是 0，取不到也算 0，不能因此崩） |
| B | 造出来的是 503，不是 429/504——否则后面全是空验证 |
| C | order 侧序列带 `uri="/orders"`，网关侧是 `UNKNOWN`（这就是规则排除 UNKNOWN 的依据） |
| D | 规则在进程里加载且 `health=ok` |
| E | firing 的 labels 就是 `application=yichen-order-service` + `uri=/orders` |
| E2 | `UNKNOWN` 那条没有一起 firing |
| F | 流量停了之后告警自己解除，不需要人点 |

## 负向：去掉 `uri!="UNKNOWN"` 会怎样

把规则里的过滤拿掉、`kill -HUP`、再跑一遍：只有 E2 红，firing 里多出
`{application="yichen-gateway", uri="UNKNOWN"}`。E 仍绿——因为 order 那条本来就该响。
一次故障两条告警、其中一条说不出接口，这就是"同一次失败叫两遍"的样子。

**这里踩了个坑，值得单独记**：macOS 的 `sed -i ''` 是"写临时文件再改名"，会换 inode；
`rules.yml` 是单文件 bind-mount，改名之后容器里那个路径直接消失（`no such file or directory`），
Prometheus 报 `Failed to apply configuration` 并**保留旧规则继续跑**。
于是负向看起来"通过"了，其实测的是旧规则——一次假绿。正确做法是原地截断写（`open(p,'w')`），
或改完确认容器内文件还在、`/api/v1/rules` 里的表达式确实变了。

## 代价

这一步约 4 分钟，跑在 CI 的 `integration-ops` 里，会临时改 Nacos 再恢复（`finally` 里恢复，
和 `verify-order-budget.py` 同一套写法）。换来的是：**告警第一次有了"真的响过"的证据。**
