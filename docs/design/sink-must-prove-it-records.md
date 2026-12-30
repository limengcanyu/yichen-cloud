# 群里的条数是不是真的：接收端没记账时，一切「没喊」都不可信

从第一百五十二轮到第一百六十轮，每一轮的判据都是同一个形状：**群里收到几条**。
静默期 0 条、到期补 1 条、恢复不补、别人的页不许当成我的——这些数字全部来自一个东西：
`alert-sink.py` 往 jsonl 里写下的那几行。

这一轮问它的底座：如果接收端根本没在记账，那些 0 是从哪来的？

## 现象：脚本自己静默失效，结论漂亮地成立

本轮的探索脚本放在 `/tmp`，用 `__file__` 往上推两级算仓库根：

```
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
```

`/tmp/exp161.py` → `/tmp` 的上一级 → `/`，于是 `alert-sink.py` 的路径变成
`/scripts/alert-sink.py`。进程一秒就退：

```
$ cat /tmp/exp161c-sink.log
python3: can't open file '/scripts/alert-sink.py': [Errno 2] No such file or directory
```

端口没起、jsonl 一个字没写。而脚本读「jsonl 有几行」得到 0，于是：

| 时点 | 脚本看到的 | 结论 |
| --- | --- | --- |
| 静默期 | hits=0 | 「静默期群里没声」✓ 成立 |
| 静默到期 | hits=0 | 「到期也没补喊」✓ 成立（其实什么都没测） |
| 塞一条同组新告警 | hits=0 | 「新告警也没带出来」✓ 成立（同上） |

连着三次实验，全是假绿，而且**每一行的格式都很正常**。直到发现 sink 进程根本没起来，
才发现这三组结论一个字都不能用。

这正是「静默失效」这一族最要命的一层：**验证脚本自己也会静默失效**。
它不报错、不超时、不异常，它只是把「什么都没发生」读成「什么都没发生」。

## 改法：先证明它在记账，再谈几条

`scripts/verify-sink-selfcheck.py`（8 项）。核心是一个正面控制（positive control）：
推一条带本轮记号的探针，**等到 jsonl 里真的出现这一行**，才允许后面的判据开始数条。

| 项 | 判据 | 它挡的是什么 |
| --- | --- | --- |
| A1 | `GET /` 自报的 pid 就是我起的进程，records=0 | 端口通着但蹲着别人的进程 |
| A2 | 推一条带记号的探针 → jsonl 里真多了一行 | 端口通、回 200、但没落盘 |
| A3 | 再推一条 → 账本继续涨 | 「同一页只记一次」导致条数永远 1 |
| B1 | 哑 sink（端口通、回 200、不写盘）→ 控制必须失败 | 只看 HTTP 状态码就以为记上了 |
| B2 | 哑 sink 自报 records=999，实际 0 行 → 控制不许信自报 | 相信对端自报的计数 |
| C1 | 端口上的 pid 与自报 pid 对不上 → 控制必须失败 | 冒名端口 |
| D1 | `--out` 指到不存在的目录 → 进程起不来或回 500 | 写失败被吞掉（150 的老账） |
| E1 | 静态审计：起了 sink 却没有正面控制的脚本，列出来 | 下一个脚本再踩同一个坑 |

反证开关 `--blind-control`：把控制退化成「端口回 200 就算记账」——B1/B2 立刻变红。
它证明的正是本轮的观点：**端口通 ≠ 记账**。

`--strict` 让 E1 从「列出」变成「判红」。**本轮不接 `--strict`**：现有 20 个起了 sink 的
脚本里 19 个还没有正面控制，一次全改会把这一轮的 CI 变成一片红。先立尺子，
下一轮再一个一个把它们接上（一次一个组件）。

## 为什么不能只信 `/metrics` 的 records

`alert-sink.py` 从 150 起就自报 `yichen_alert_sink_records_total`。问题是：**自报的数
和被记账是两件事**。B2 就是照着这个造的——一个只回 200、不写盘、自报 999 的端点。
值班看到的仪表盘漂亮，账本是空的。

所以控制必须做在「账本」这一侧：数 jsonl 的行，而不是问服务「你记了几条」。

## 实测

| 跑法 | 结果 |
| --- | --- |
| 主路 `python3 scripts/verify-sink-selfcheck.py` | **8/8**（`/tmp/ss-main.log`），约 3 秒 |
| 反证 `--blind-control` | **6/8**，红在 B1/B2（`/tmp/ss-blind.log`） |
| 反证 `--strict` | **7/8**，红在 E1（`/tmp/ss-strict.log`），列出 19 个待接线的脚本 |

## 踩到的坑

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 脚本放 /tmp 后 `__file__` 推根 | 根算成 `/`，sink 路径 `/scripts/alert-sink.py`，进程秒退 | 探索脚本里把 ROOT 写死成仓库绝对路径，或干脆放回仓库 `scripts/` 下跑 |
| 端口通就当起来了 | `port_busy()` 为真但进程已退出（上个实例残留） | 端口通 + `port_pid() == proc.pid` 双判（93 轮踩过，这次又踩） |
| `global` 漏写 | `run()` 里给 `DUMB` 赋值后，`DUMB.shutdown()` 报 UnboundLocalError | `run()` 开头 `global DUMB` |

## 动到的文件

- `scripts/verify-sink-selfcheck.py`（新增，8 项，`--strict` / `--blind-control` / `--port`）
- `docs/design/sink-must-prove-it-records.md`（本文件）
- `.github/workflows/build.yml`（新增步骤，默认非 strict，约 3 秒）
- `docs/CHANGELOG.md`、`docs/TESTING.md`、`README.md`
