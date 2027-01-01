# yichen-cloud

基于 **Spring Cloud 2025.1.5（Oakwood）+ Spring Boot 4.0.10 + Spring Cloud Alibaba 2025.1.0.0** 的电商域微服务骨架，
JDK 21、Maven 多模块。跑通的不只是"能启动"，而是完整链路：登录 → 下单 → 扣库存 → 建支付单 → 支付回调 → 订单变已支付。

[![build](https://github.com/limengcanyu/yichen-cloud/actions/workflows/build.yml/badge.svg)](https://github.com/limengcanyu/yichen-cloud/actions/workflows/build.yml)

## 技术栈

| 能力 | 选型 | 版本/说明 |
| --- | --- | --- |
| 基础框架 | Spring Boot | 4.0.10（Jackson 3、Spring Security 7、Spring Framework 7） |
| 微服务 | Spring Cloud | 2025.1.5（Oakwood，组件全线 5.0.x） |
| 注册/配置 | Nacos | Spring Cloud Alibaba 2025.1.0.0 + Nacos 3.1.1 |
| 网关 | Spring Cloud Gateway | `spring-cloud-starter-gateway-server-webflux`（5.x 新坐标） |
| 服务调用 | OpenFeign + LoadBalancer | 配合 Resilience4j 熔断降级 |
| 容错 | Resilience4j | Feign `fallbackFactory` 降级 |
| 限流 | Sentinel（网关侧） | 路由级 QPS 规则（10/50/30），429 统一错误体，CI 有实跑断言 |
| 消息 | Kafka | Spring for Apache Kafka，消费幂等 + 3 次重试 + DLT + 定时对账补偿 |
| 持久层 | MyBatis-Plus | 3.5.17（`mybatis-plus-spring-boot4-starter`）+ 乐观锁 |
| 缓存/锁 | Redis | StringRedisTemplate + JSON，附轻量分布式锁 |
| 鉴权 | JWT（HS256） | Spring Security 7 资源服务器，网关统一验签 |
| 可观测 | Micrometer Tracing + Zipkin + Prometheus + Grafana | traceId 贯通网关与全部服务 |
| 文档 | springdoc-openapi 3.0.3 | 各服务 `/swagger-ui.html` |

## 目录结构

```
yichen-cloud
├── yichen-common                  # 公共能力，只放技术能力，不放业务
│   ├── yichen-common-core         # 统一响应、错误码、登录上下文、常量
│   ├── yichen-common-web          # 全局异常、链路 ID、接口文档
│   ├── yichen-common-security     # JWT 签发/校验内核（无 Web 依赖，网关与服务共用）
│   ├── yichen-common-security-web # Servlet 侧安全装配：资源服务器、内部密钥、上下文还原
│   ├── yichen-common-data         # MyBatis-Plus 插件、审计字段、分页转换
│   ├── yichen-common-cache        # Redis 读写、缓存键规范、幂等/锁
│   ├── yichen-common-mq           # 事件信封、主题常量、Kafka 发布器
│   └── yichen-common-openfeign    # 上下文透传、统一错误解码
├── yichen-api                     # 服务间契约：Feign 客户端 + DTO + 事件负载 + 降级工厂
├── yichen-platform                # 平台层（与业务无关）
│   ├── yichen-gateway             # 8088 入口：路由、JWT 验签、登出黑名单、CORS、限流、熔断
│   └── yichen-auth                # 8200 登录、刷新令牌、登出
├── yichen-services                # 业务层（按领域独立部署、独立数据库）
│   ├── yichen-user-service        # 8201
│   ├── yichen-product-service     # 8202
│   ├── yichen-inventory-service   # 8203
│   ├── yichen-order-service       # 8204
│   └── yichen-payment-service     # 8205
├── scripts                        # 运维/回归脚本（不参与构建）
│   ├── start-all.sh               # 一键启动 7 个服务（跳过已监听端口 + 健康等待 + 失败打日志）
│   ├── stop-all.sh                # 一键停止（pid 文件优先，缺失时按 jps 兜底）
│   ├── smoke.py                   # 接口级回归：主链路 + 越权 + 错误契约 + 取消 + 退款 + 库存
│   ├── verify-refund.sh           # 退款闭环端到端验证（迟到支付 → 自动退款）
│   ├── verify-callback.sh         # 支付回调验签验证（签名/重放/金额篡改）
│   ├── verify-query.sh            # 主动查单验证（回调丢失时反查渠道补单）
│   ├── alert-sink.py              # 本地告警接收端（落盘，当链路探针）
│   ├── verify-sink-selfcheck.py      # 群里的条数是不是真的：推一条必须真落一行，哑 sink 与自报的 records 都要识破；E1 带 KNOWN_UNGUARDED 明账判红（8 项，3 秒）
│   ├── sink_guard.py              # 尺子自证器：推一条带记号的哨兵，等它真落进 jsonl 才放行；等不到就 SystemExit（已接 4 个静默脚本，可独立 --port 跑）
│   ├── alert-forward.py           # 告警转发：Alertmanager → 飞书/钉钉群机器人，「开始于」按北京时间渲染并标注；两个渠道都配就都发，任一回的业务码非 0 则回 502 让 AM 重试
│   ├── alert-escalate.py          # 按时间升级：读 AM 的 active 告警，超过 10 分钟没人管就换一条出口再说一遍（同一条只升一次，恢复后清账）；群机器人没有 ack，所以只能按时间判
│   ├── watchdog-guard.py          # 死人开关的外人：坐在 0.0.0.0:9101 读心跳里的评估时刻（15s 一条），落后超 120s 就绕过 AM 直接推群；另暴露 /metrics 让 Prometheus 抓它的存活；绑 0.0.0.0 是必须的——AM 从容器来，绑 loopback 在 Linux 上一条都收不到
│   ├── stress-order.py            # 并发抢购压测：N 并发抢 M 件，校验不超卖、失败原因准确
│   ├── stress-multi-item.py       # 交叉下单：两商品反向顺序并发，验库存侧加锁顺序不死锁
│   ├── verify-pay-close-race.py   # 竞态：迟到支付自动退款 / 支付后关单不误杀 / 库存守恒
│   ├── verify-idempotency.py      # 幂等：失败不占锁 / 重复被拒 / 同 key 并发只成一单
│   ├── verify-refund.py           # 退款：金额上限 / 部分退款 / 同单幂等 / 并发只打一次款
│   ├── verify-degrade.py          # 故障注入：停掉库存服务，验 503 语义 / 熔断 / 恢复 / 库存不动
│   ├── verify-mq-down.py          # 故障注入：停掉 Kafka，验下单不受影响、库存准确、恢复后 offset 增长
│   ├── verify-sales.py            # 商品销量：按件数累加 / 同一条事件重投不重复累加
│   ├── verify-ratelimit.py        # 网关限流：auth 10 / order 50 QPS、429 统一错误体、429 带路由身份、窗口恢复
│   ├── verify-config-refresh.py   # 配置热刷新：改 Nacos 阈值不重启即生效（断言容器未重启）
│   ├── verify-warmup.py           # 生产者预热：Kafka 停着能启动、恢复后第一笔事件不丢
│   ├── verify-dlt.py              # 死信：两个消费者都进 <topic>.DLT、重放能把订单救回
│   ├── verify-alert-rules.sh      # 告警：22 项——表达式 + 标签 lint + 路由投递 + 载荷形态 + 真实规则分页 + 运维入口能打开 + 解除通知 + 适配器吃 AM 真载荷 + truncatedAlerts + 分页标题 + 恢复页时长 + 时长口径
│   ├── verify-trace.py            # 链路追踪：一次下单，五方服务必须同属一条 trace
│   ├── verify-grafana.py          # 看板：数据源/面板/每条查询真的能出数（429 需真限流）
│   ├── verify-cache.py            # 库存缓存：扣减/回补失效、并发一致性、击穿、穿透、订单自清理
│   ├── verify-close-throughput.py # 关单吞吐：积压 N 单必须一轮清完，不能每轮只关 50 个
│   ├── verify-redis-down.py       # Redis 停机：先等容器真停，再验查询降级、下单 503 不重复扣款
│   ├── verify-oversell.py         # 并发抢购：不超卖 + 流水与订单数对齐
│   ├── verify-feign-timeout.py    # 下游卡住：调用方按时放弃 + 不留孤儿流水
│   ├── verify-reconcile.py        # 库存对账：孤儿流水清理 + 不误伤真订单
│   ├── verify-pay-query.py        # 主动查单：回调丢失能补回 + 关单后退款
│   ├── verify-close-sync.py       # 关单与支付单同步：不留僵尸单
│   ├── verify-zombie-cleanup.py   # 存量僵尸单清理：逐条问订单、留流水、能收敛
│   ├── verify-payment-feign-timeout.py # 调下游的纪律：超时 / 预算 / 熔断 / 调度线程分开
│   ├── verify-refund-timeout.py   # 退款渠道超时：判成结果未知、退出重试、人工收尾
│   ├── verify-refund-retry-fairness.py # 退款重试不饿死：选单按 update_time 轮转
│   ├── verify-query-plan.py       # 查询计划体检：退款重试 / 主动查单 / 僵尸清理 / 库存回补走不走索引（18 项）
│   ├── verify-order-list-nplus1.py # 我的订单列表：一页 N 单只发一次明细查询（5 项）
│   ├── verify-stock-release-stuck.py # 库存回补毒单：可列出、可手动重试、不被误碰；连不上库时自带 ps/logs（9 项）
│   ├── verify-refund-unsettled.py # 退款悬单：UNKNOWN + FAILED 能列清单、能人工收尾（7 项）
│   ├── verify-refund-reopen.py # 退款 FAILED 重开：死单 → 重开 → 重试 → 退成功（8 项）
│   ├── verify-refund-query.py # 退款自动查单：只认确定答案，查不到/金额不一致一律不许猜（12 项）
│   ├── verify-refund-query-alerts.py # 查单自己坏掉要有人被叫醒：规则指向真指标、告警真的 firing（11 项）
│   ├── verify-stock-release-reopen.py # 库存回补毒单重开：毒单 → 重开 → 补成功（8 项）
│   ├── verify-stock-release-quantity.py # 库存回补按流水数量 · 下游挂了不标记（8 项）
│   ├── verify-stock-release-missing-items.py # 明细缺失不算已回补：失败计数并进毒单清单（6 项）
│   ├── verify-backlog-metrics.py # 积压指标与告警规则：毒单/悬单/outbox/退款在途（12 项）
│   ├── verify-query-job-gate-metrics.py # 暂停能被看见：paused/时长指标 + 两层告警（10 项）
│   ├── verify-order-budget.py     # 下单响应预算：预算不足时主动 503，不落单不扣库存（7 项）
│   ├── verify-http5xx-by-uri.py   # 5xx 按接口报警真响一次：labels 是 /orders、载荷已渲染、解除也送达、解除载荷身份不丢、时长与亲眼看的一致、真实载荷翻出的群文案对（13 项）
│   ├── verify-order-outbox.py     # 订单事件 outbox：停 Kafka 不丢、恢复补投、DEAD 可重开（14 项）
│   ├── verify-outbox-retention.py # outbox 保留期清理：过期 SENT 物理删除、PENDING/DEAD 不碰（8 项）
│   ├── verify-scheduler-isolation.py # 调度线程池隔离：中继卡住时关单仍准点（6 项）
│   ├── verify-reconcile-schedule.py # 库存对账真的在跑：线程 / 窗口内计数再涨 / 每轮日志 / 水位推到探针（6 项）
│   ├── verify-scheduler-alerts.py # 调度停摆告警：规则已加载 / 计数器在涨 / 窗口与节拍匹配（5 项）
│   ├── verify-alert-grouping.py  # 告警分组：同服务同规则合页 / 两服务两页 / 两规则两页（6 项）
│   ├── verify-alert-forward.py   # 群机器人适配器：端口预检 · 飞书/钉钉文案 · 两种加签 · 截断提示 · 缺字段兜底 · 注入压平 · 5000 字符预算 · 失败 502 · dry-run · 标题带分组 · 恢复页持续时长（带口径）（16 项）
│   ├── verify-metric-coverage.py # 指标覆盖审计：每个 yichen_ 指标都有规则或白名单理由（6 项）
│   ├── verify-container-health.py # 容器体检：退出 / OOM / 自动重启 / 堆参数写反（5 项）
│   ├── verify-alert-delivery.py   # 告警链路：触发 → AM 分组 → webhook 收到 → 恢复后解除（5 项）
│   ├── verify-alert-span.py       # 恢复页「持续」是真数值：真停 user-service 触发真规则、真恢复，比对 AM 里响着的窗口（6 项，约 2.5 分钟）
│   ├── verify-alert-grouping-resolved.py # 两个服务一起宕：两组各一页、只起一个时解除页不装还在响的那个、`application` 是规则补出来的真服务名（9 项，约 4 分钟）
│   ├── verify-alert-for-window.py # 闪断到底报不报：停 35 秒（< for: 1m）进过 pending 但绝不 firing、接收端一条不收；对照组停 85 秒必须响（6 项，约 4.5 分钟）
│   ├── verify-alert-delivery-retry.py # 接收端不在时告警去哪了：投递失败被判红前被记下、接收端回来 100 秒内补投、补的还是当初那条（7 项，约 51 秒）
│   ├── verify-alert-time-format.py # 文案里的「开始于」是几点：07:06:23Z 必须写成 15:06:23（北京时间），进程时区换成 UTC 也不许漂，别人的页混在日志里也不许抓错（9 项，15 秒）
│   ├── verify-alert-message-budget.py # 一条消息到底多长：预算含头尾（长标签封顶 120）、单条超预算给截断版而不是空页（8 项，10 秒）
│   ├── verify-alert-forward-delivery.py # 适配器怎么回 Alertmanager：配两个渠道就发两个、渠道回 200 但业务码非 0 判失败（回 502 让 AM 重试）、部分失败点名已成功的渠道（9 项，6 秒）
│   ├── verify-alert-forward-dedupe.py # 同一页重推不会刷屏：按渠道记成功凭据、失败不记账（否则重试被自己挡住）、换 startsAt 才算新页（11 项，4 秒）
│   ├── verify-alert-forward-dedupe-restart.py # 重启还记不记得：去重表落盘、过期键启动即丢、坏行/不可写路径不让进程起不来（10 项，5 秒）
│   ├── verify-alertmanager-config-guard.py # 改坏配置会不会把通道改哑：reload 被拒、旧配置逐字没变、仍能收告警、字节还原（6 项，3 秒）
│   ├── verify-alert-label-coverage.py # 新服务上线后 application 还在不在：targets 与 label_replace 正则必须逐一对上（5 项，秒级）
│   ├── verify-alert-rule-test-coverage.py # 规则写了不等于测过：每条 alert 都得有用例、用例不能指着已改名的规则、promtool 真跑一遍（5 项，6 秒）
│   ├── verify-alert-sink-rotate.py # 接收端落盘到点轮转：8MB 滚一份、轮转不丢行、keep 说了算、并发不出半行（6 项，2 秒）
│   ├── verify-alert-latency-budget.py # 停服务到群里看到要多久：scrape/for/group_wait 四段逐段量，另有 150 秒硬上限（6 项，约 2 分 20 秒，会 pause 再 unpause user-service）
│   ├── verify-alert-eval-cost.py # 规则评估耗时：每组 ≤50ms、单条均 ≤15ms、合计 ≤100ms，顺带查「改完没 reload」（5 项，0.2 秒，只读）
│   ├── verify-alert-storm.py # 一次故障风暴：三十条告警 → 三十条消息，或二十条挤一条（9 项，约 40 秒）
│   ├── verify-alert-blind.py # 监控自己瞎了两分钟，群里一个字都没有（7 项，约 4 分钟，会停 Prometheus）
│   ├── verify-alert-watchdog.py # 监控自己瞎了谁来喊：自抓自评是循环依赖，AM 会把心跳念旧，只有注解里的评估时刻会冻住（12 项，约 8 分钟，会 pause Prometheus；心跳按"无 instance、无 probe 标"认领，C1 判间隔 8~60 秒，C2 判"120 秒内等到过一条 ≤40 秒的"且先量两机钟差按 lag-skew 判、钟差超 5 秒直接拒判，`--blind-identity` / `--inject-cadence N` / `--inject-stale S` / `--inject-skew N` 是反证开关）
│   ├── verify-alert-guard-liveness.py # guard 自己挂了谁去喊人：Prometheus 抓它的 /metrics，kill 掉 up=0 → 规则进群（11 项，约 7 分钟，会真 kill 一次；B3 只认不带 probe 标的同名告警，D2 判「评估时刻在未来」必须 alarm，D3 pause 掉 Prometheus 判「校准过期」必须 alarm，`--inject-presence` / `--blind-clock` / `--blind-calibrate` 是反证开关）
│   ├── verify-alert-channel-dead.py # 投递成功≠被看见：按渠道记 last_success，哑了就让另一条渠道喊（10 项，约 90 秒，自起假机器人）
│   ├── verify-alert-escalation.py # 消息到了群里但没人管：按时间升级、只升一次、恢复后清账、喊完还在就升第二级、记账跨重启；六条反证（2 分钟的不升、心跳不升、钟差改了就不升、for 不加就不升、第二级关掉就只喊一次、不读账就重喊）（13 项，约 6 分钟，自起三件 + 9105 上六对实例，`--blind-skew` / `--blind-for` / `--blind-level2` / `--blind-state` 是反证开关）
│   ├── verify-alert-escalator-liveness.py # 升级进程自己挂了谁去喊人：起 escalate → 等旧账自己 resolved → 证明"人活着就不响" → 真 kill 一次 → up=0 → for 1m → AM → 群 → 拉回来就不响（6 项，约 6 分钟，只 kill 自己起的 pid；`--blind-kill` 是反证开关）
│   ├── verify-alert-sink-liveness.py # 告警原文的账本自己哑了：起 sink 真落盘 → 先验 Prometheus 自己写得进 WAL → 等旧账 resolved → 证明「活着就不响」→ 真停一次进群 → 拉回来 → 文件改只读造「能收不能写」（8 项，约 9 分钟；`--blind-write` 是反证开关）
│   ├── verify-am-blind.py # Alertmanager 自己哑了谁去喊人：真 pause 一次 AM 容器（进程还在、端口还在、就是不答话）→ guard 在 51~84 秒内绕开 AM 喊一声 → 恢复说一声 → Prometheus 的投递账记下了失败（6 项，约 7 分钟；`--blind-hold` 是反证开关）
│   ├── verify-alert-silence.py # 静默是人的豁免：真建一次静默 → 静默期群里 0 条 → 到期补 1 条 → 再等 30 秒还是 1 条；另一条配"打错一个后缀"的静默必须没被罩住；最后审台账看有没有超期静默（8 项，约 3 分 20 秒，自起 sink，只读 AM 的 /api/v2/*；`--blind-hold` / `--audit-only` 是反证与巡检开关）
│   ├── verify-silence-swallows-recovery.py # 静默会吞掉恢复：静默期内自愈 → firing 与 resolved 一条都不来、到期也不补；对照组（同样自愈但不静默）必须各到 1 条（8 项，约 3 分钟，自起 sink，只读 AM 的 /api/v2/*；`--blind-hold` / `--audit-only` 是反证与巡检开关）
│   ├── verify-silence-scope.py # 静默的作用域是标签：一条只写 application 的宽静默会连带按住同服务的三个 alertname，域外必须照常进群；审计点名宽静默、不点窄的（8 项，约 3 分钟，自起 sink，只读 AM 的 /api/v2/*；`--blind-hold` / `--audit-only`）
│   ├── verify-silence-defers-escalation.py # 静默只是把债攒着：期内 not tracked/0 条，到期第一轮轮询就够 age、立刻喊一次「已经 N 分钟没人管」，那 N 分钟含静默期；域外不静默的那条当尺子（8 项，约 100 秒，自起 escalate :9103 + 假群 :9115，只读 AM 的 /api/v2/*；`--blind-hold` 反证）
│   ├── verify-escalation-tells-silence.py # 升级不能假装那段时间有人在看：引擎记静默账（suppressed+silencedBy），到期升级时在 description 点一句「其中约 X 在静默里（静默 <id>）」，域外那条不误伤；重启 --blind-silence 的引擎做反证（9 项，约 3 分钟，自起 escalate :9103 + 假群 :9116，只读 AM 的 /api/v2/*；`--blind-hold` 反证）
│   ├── verify-silence-account-survives-restart.py # 静默账要跨得过重启：引擎在静默期内被停掉、到期后才起来（新进程没见过 suppressed），silencedItems 仍从状态文件恢复、seconds 用 now-first 兜底，到期文案仍点名静默；--blind-state 反证（9 项，约 3.5 分钟，自起 escalate :9103 + 假群 :9117）
│   ├── verify-silence-not-yet.py # 静默的 startsAt 在未来：pending 期间台账如实标 pending、探针照旧 active 且群已进 1 条，到点才生效、生效与到期都不再补发；对照那条 startsAt=now 立刻按住；审计点名「10 分钟内要生效」的 pending（10 项，约 2 分钟，自起 sink，只读 AM 的 /api/v2/*；`--audit-only` / `--blind-hold`）
│   ├── verify-chain-coverage.py # 链路上每一跳都要有人看：6 个 job 逐个对 up 规则，缺口必须带 evidence；再真 kill 一次适配器看它会不会喊（7 项，约 1 分 50 秒，自起 sink+适配器，零第三方依赖；端口被占就红，不杀进程）
│   ├── verify-alert-deadman.py # 心跳断了谁去喊人：守护进程读评估时刻、超时绕过 AM 直接推群；A0 从非 loopback 地址灌心跳、A2 从 AM 容器里探（9 项，约 4 分钟，pause Prometheus 190s；B3 排除带 probe 标的同名探针，`--inject-presence` / `--blind-probe` 是反证开关）
│   ├── verify-query-budget.py     # 主动查单的时间预算：渠道慢时一轮守 20 秒（6 项）
│   ├── verify-query-fairness.py   # 主动查单的公平性：预算不够时最老的单也得轮到（7 项，先暂停定时任务独占游标）
│   ├── verify-zombie-fairness.py  # 僵尸单清理的公平性：队头清不动的单不能堵死后面的（6 项）
│   └── replay-dlt.sh              # 死信重放：把 <topic>.DLT 的消息投回原 topic
├── deploy                         # 基础设施编排
│   ├── docker-compose.yml         # 中间件 + 7 个业务服务的镜像编排
│   ├── Dockerfile                 # 业务服务运行镜像（只装 jar，编译在宿主机）
│   ├── sql/                       # 建库建表 + 演示数据（首次启动自动执行）
│   ├── nacos-config/              # 配置中心示例（可选）
│   └── prometheus/                # 采集配置 + 告警规则（rules.yml）
└── docs                           # 架构说明、测试规范
```

## 工程质量

CI 三个 job 并行：`格式 + 静态检查 + 单测`（1 分钟）、`集成验证 A · 业务链路`（18 分钟）、
`集成验证 B · 调度 · 告警 · 故障注入`（19 分钟），整轮约 20 分钟。两个集成 job 各起一套栈、
按"会不会停基础设施"划分，理由见 `docs/design/ci-parallel-jobs.md`。

格式、静态规则、单测三道关卡都绑在 `mvn verify` 上，CI 跑的是同一条命令：

```bash
mvn verify           # 格式化校验 + 静态检查 + 300 个单测（CI 执行的就是这条）
mvn spotless:apply   # 格式不合规时自动修
```

- **格式化**：Spotless + palantir-java-format，120 列、4 空格，配置在根 `pom.xml`；
- **静态检查**：Checkstyle 22 条规则，见 `config/checkstyle/checkstyle.xml`。只挑"写错了会出事"的
  （空 catch、漏花括号、字符串用 `==` 比较、switch 漏 default、`import *`、命名约束），
  格式类规则交给 Spotless，两边不重叠；
- **豁免**：测试方法名用 `should_xxx_when_yyy`、日志字段用 `log`，写在 `config/checkstyle/suppressions.xml`；
- **IDE**：`.editorconfig` 让 IDEA、VSCode 自动对齐缩进与换行，不用手动同步设置。

## 快速开始

### 1. 启动基础设施

```bash
cd deploy
MYSQL_PORT=3307 docker compose up -d   # 3306 常被别的项目占着，本项目统一映射到 3307
docker compose ps                      # 等待 mysql / nacos / kafka 均为 healthy 或 running
```

`MYSQL_PORT` 必须显式传：compose 里是 `${MYSQL_PORT:-3306}`，默认 3306，本机若已有别的
MySQL 占着 3306，容器会直接起不来（`Bind for 127.0.0.1:3306 failed: port is already allocated`）。

compose 里没有写死 `container_name`，容器名由项目名生成（`yichen-cloud-mysql-1` 这类），
避免和本机其它项目的同名容器（`yichen-redis`、`yichen-mysql`）冲突；也正因如此，请用
`docker compose exec mysql ...` 而不是 `docker exec yichen-mysql ...` 进入容器。

| 组件 | 地址 | 说明 |
| --- | --- | --- |
| Nacos | http://127.0.0.1:8848/nacos | 本地已关闭鉴权 |
| Zipkin | http://127.0.0.1:9411 | 链路查询 |
| Prometheus | http://127.0.0.1:9090 | 指标与告警规则 |
| Alertmanager | http://127.0.0.1:9093 | 告警分组与分发 |
| Grafana | http://127.0.0.1:3000 | admin / admin，看板「Yichen 服务概览」已预置 |
| MySQL | 127.0.0.1:3307 | root / yichen123456 |
| Kafka | 127.0.0.1:29092 | 宿主机入口 |
| Swagger UI | http://127.0.0.1:8088/swagger-ui.html | 6 个服务聚合，下拉切换 |

### 2. 启动服务（两种方式，二选一）

两种方式占用同一批端口（8088、8200~8205），**不能同时跑**。先在根目录编译：

```bash
mvn -DskipTests package
```

**方式 A：整栈容器化（换台机器也能一条命令跑起来）**

```bash
cd deploy
MYSQL_PORT=3307 docker compose up -d --build
docker compose ps        # 7 个业务服务等到 healthy，约 75 秒
```

镜像里只有 jar，不跑 Maven——7 个服务共用一套父子工程，在镜像里各编译一次会把依赖下载 7 遍。
所以顺序固定是「先宿主 `mvn package`，再 `docker compose build`」。

容器内的服务之间用 compose 服务名互访（`mysql:3306`、`kafka:9092`、`nacos:8848`），
和宿主机映射出去的端口（`3307`、`29092`）不是一回事，这个区别最容易踩。

**方式 B：本机进程（改完代码只重启一个服务时更快）**

```bash
# 一键启动 7 个服务（已监听的端口会跳过，起完自动做健康检查）
scripts/start-all.sh

# 只重启某几个
scripts/stop-all.sh order payment
scripts/start-all.sh order payment
```

脚本做的事，就是以前手工敲的那一长串：按 `MYSQL_PORT=3307` 起 jar、把日志写到
`/tmp/run-<jar 名>.log`、pid 落到 `.run/`，然后逐个 `/actuator/health` 等到 200；
有服务起不来会打印它的日志尾部 20 行，不用再去翻文件。

⚠️ 切到方式 B 之前先 `cd deploy && MYSQL_PORT=3307 docker compose stop gateway auth user-service product-service inventory-service order-service payment-service`，
否则端口被容器占着，脚本会判成「已运行」而跳过。另外 `deploy/prometheus/prometheus.yml`
里的抓取目标写的是容器服务名，用本机进程跑服务时要改回 `host.docker.internal:<端口>`。

```text
项目根：/Users/rock/IdeaProjects/yichen-cloud
java：.../jdk-21.0.13+9/Contents/Home/bin/java（openjdk version "21.0.13"）
== 启动 ==
  [START] auth 端口 8200  pid 84033  日志 /tmp/run-yichen-auth.log
  ...
== 等待健康（最多 90s） ==
  [OK]   auth :8200
  ...
全部就绪。网关 http://127.0.0.1:8088 ，冒烟：python3 scripts/smoke.py
```

常用覆盖：`JAVA_BIN` 指定 java、`HEALTH_TIMEOUT=120` 放慢等待、`GATEWAY_PORT` 换网关端口。
停服务默认只等 3 秒就强杀（`GRACE_TIMEOUT` 可调）——实测这套服务在本机对 SIGTERM 不响应，
不这样处理，停一次要两分半。

也可以直接在 IDEA 里各模块运行 `*Application` 主类，但端口要和脚本里的一致（网关 8088）。

端口被占用时不必改代码，直接覆盖：

```bash
SERVER_PORT=8088 java -jar yichen-platform/yichen-gateway/target/yichen-gateway-1.0.0-SNAPSHOT.jar
```

各服务的数据源、Nacos、Kafka、Redis 地址同样全部支持环境变量覆盖
（`MYSQL_HOST/PORT/USERNAME/PASSWORD`、`NACOS_SERVER_ADDR`、`KAFKA_BOOTSTRAP_SERVERS`、`REDIS_HOST/PORT`）。

### 3. 验证全链路

演示账号：`admin / admin123`（管理员）、`demo / admin123`（普通用户）。

```bash
# 登录，拿 token
TOKEN=$(curl -s -X POST http://127.0.0.1:8088/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"demo","password":"admin123"}' | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['accessToken'])")

# 下单（X-Idempotency-Key 防重复提交，重复提交会返回 4003）
ORDER=$(curl -s -X POST http://127.0.0.1:8088/api/orders \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'X-Idempotency-Key: demo-001' \
  -d '{"items":[{"productId":1001,"quantity":2}],"remark":"第一次下单"}')
echo $ORDER
ORDER_NO=$(echo $ORDER | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['orderNo'])")
PAY_NO=$(echo $ORDER | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['paymentNo'])")

# 模拟支付成功（本地调试用；生产置 yichen.payment.mock-pay-enabled=false 后此接口返回 403）
curl -s -X POST "http://127.0.0.1:8088/api/payments/$PAY_NO/mock-pay" -H "Authorization: Bearer $TOKEN"

# 渠道异步回调（无 JWT，靠 X-Pay-Signature 验签；待签串与算法见 docs/CHANGELOG.md 第七轮）
# POST /api/payments/callback/{channel}

# 查询订单：状态应在 1 秒内由 PENDING_PAYMENT 变为 PAID（Kafka 事件驱动）
curl -s "http://127.0.0.1:8088/api/orders/$ORDER_NO" -H "Authorization: Bearer $TOKEN"
```

幂等与缓存验证：

```bash
# 同一个幂等键再下一次单 -> HTTP 409 + {"code":4003,"message":"订单重复提交"}
# 库存校验：把 quantity 调大 -> HTTP 409 + {"code":3001,"message":"商品 1001 库存不足，剩余 100"}
# 未带 token 访问 -> 网关直接 401
curl -i http://127.0.0.1:8088/api/orders
# 普通用户访问管理接口 -> 403（@PreAuthorize 与全局异常处理都已对齐）
DEMO=$(curl -s -X POST http://127.0.0.1:8088/api/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"demo","password":"admin123"}' | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['accessToken'])")
curl -i "http://127.0.0.1:8088/api/users?pageNum=1&pageSize=10" -H "Authorization: Bearer $DEMO"
# 登出后用旧 token 再访问 -> 401（jti 已进 Redis 黑名单）
curl -s -X POST http://127.0.0.1:8088/api/auth/logout -H "Authorization: Bearer $DEMO"
curl -i http://127.0.0.1:8088/api/auth/me -H "Authorization: Bearer $DEMO"
# 网关限流：登录路由 10 QPS，压 30 个并发 -> 一部分 429 + {"code":429,"message":"触发网关限流，请稍后重试"}
seq 1 30 | xargs -P 30 -I{} curl -s -o /dev/null -w "%{http_code}\n" \
  -X POST http://127.0.0.1:8088/api/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"x"}' | sort | uniq -c
```

本机已按上述脚本实跑通过：登录 200 → 下单 200（`PENDING_PAYMENT`，返回 `paymentNo`）→
支付 200 → 1 秒内订单变 `PAID` 且库存从 100 扣到 98；重复幂等键返回 409/4003；
超量下单返回 409/3001 且库存未被扣减；无 token 401、普通用户访问管理接口 403、登出后 401。

### 4. 接口文档

网关把 6 个服务的 OpenAPI 聚到一个入口：

```text
http://127.0.0.1:8088/swagger-ui.html
```

右上角下拉框切服务，点 **Authorize** 填登录拿到的 accessToken 就能直接 Try it out。
文档里的 `servers` 统一写成 `http://127.0.0.1:8088/api`，所以请求会走网关——
路由、鉴权、限流都和线上一致，不会被绕过去。

单个服务的文档仍可直连（`http://127.0.0.1:8205/v3/api-docs` 这类），但只有聚合入口
能在浏览器里可用，因为直连时 springdoc 填的是服务自己的地址。

内部接口（`/internal/**`，靠 `X-Internal-Key` 保护）标了 `@Hidden`，不出现在文档里。

### 5. 一键回归（改完代码先跑这个）

前面那些 curl 已经固化成一个脚本，只依赖 python3 标准库，断言的是真实 HTTP 行为：

```bash
python3 scripts/smoke.py                 # 26 项：健康 + 鉴权 + 主链路 + 越权 + 取消 + 退款可见 + 库存一致性
python3 scripts/stress-order.py --stock 5 --concurrency 20   # 并发抢购：20 抢 5，必须 5 成功 + 15 个 3001
python3 scripts/stress-multi-item.py                        # 两商品反向顺序并发，验不死锁
python3 scripts/verify-pay-close-race.py                    # 支付与关单竞态，验终态与退款
python3 scripts/verify-idempotency.py                       # 幂等：同 key 并发只成一单
python3 scripts/verify-refund.py                            # 退款：金额上限 / 并发只打一次款
python3 scripts/verify-degrade.py                           # 故障注入：停库存服务，验降级与自动恢复
python3 scripts/verify-ratelimit.py                          # 网关限流：阈值是否真拦住、429 体、429 的路由身份
python3 scripts/verify-config-refresh.py                     # 配置热刷新：改 Nacos 阈值，不重启即生效
python3 scripts/verify-warmup.py                             # 生产者预热：Kafka 停着能起、恢复后首条事件不丢
python3 scripts/verify-sales.py                              # 商品销量：按件数累加、重投不重复累加
python3 scripts/verify-dlt.py                                # 死信：进 DLT / 重放救回 / 重放不删消息
bash    scripts/verify-alert-rules.sh                        # 告警：表达式+标签lint+路由+载荷+分页+运维入口+适配器真载荷+截断+分页+恢复时长+时长口径（22 项，约 80 秒）
python3 scripts/verify-trace.py                              # 链路追踪：五方服务同属一条 trace（2 秒）
python3 scripts/verify-grafana.py                            # Grafana 看板：面板真的有数（35 秒）
python3 scripts/verify-cache.py                              # 库存缓存：扣减/回补失效 + 并发一致性 + 自清理（50 秒）
python3 scripts/verify-close-throughput.py                   # 关单吞吐：200 单积压必须一轮清完（90 秒）
python3 scripts/verify-order-budget.py                       # 下单响应预算：预算不足 503、不落单不扣库存（60 秒，会改 Nacos）
python3 scripts/verify-http5xx-by-uri.py                     # 5xx 按接口报警：真响一次、载荷文案已渲染、解除通知送达、解除载荷身份与时长都对、真实载荷重放过适配器（5 分钟，会改 Nacos）
python3 scripts/verify-order-outbox.py                       # 订单事件 outbox：停 Kafka 3 单不丢、恢复补投、DEAD 重开（45 秒，会停 kafka）
python3 scripts/verify-outbox-retention.py                    # outbox 保留期清理：过期 SENT 真删、未发出的一条不动（20 秒）
python3 scripts/verify-scheduler-isolation.py                 # 调度线程隔离：中继卡住关单仍准点（3 分钟，会停 kafka）
python3 scripts/verify-reconcile-schedule.py                  # 对账任务真在跑：窗口 = 间隔+60 秒（默认 660 秒，CI 180 秒）（6 项）
python3 scripts/verify-scheduler-alerts.py                    # 停摆告警不是对着死序列喊：规则已加载 / 计数器在涨 / 窗口容得下 3 轮（5 项）
python3 scripts/verify-metric-coverage.py                     # 指标覆盖审计：源码声明 / 线上有样本 / 规则引用 / 白名单四者对得上（6 项，秒级）
python3 scripts/verify-container-health.py                    # 容器体检：退出 / OOM / 自动重启 / 堆参数 + 内存水位（10 秒）
python3 scripts/verify-alert-grouping.py                     # 告警分组：一次故障一页、两个服务两页（约 1 分钟，走 AM API 塞探针）
python3 scripts/verify-alert-forward.py                      # 群机器人适配器：端口预检（谁占着就点名）、飞书/钉钉文案、加签、截断提示、注入压平、5000 字符预算、失败 502、dry-run、标题带分组、恢复页持续时长（带口径）（10 秒，16 项）
python3 scripts/verify-alert-delivery.py                     # 告警链路真推送到接收端：触发 ~90 秒 + 解除 ~35 秒（5 项，会停 inventory）
python3 scripts/verify-alert-span.py                         # 恢复页的「持续」是算出来的还是写死的：真停 user-service 等真规则响、真恢复（6 项，约 2.5 分钟，会停 user-service 并临时改 AM 路由）
python3 scripts/verify-alert-grouping-resolved.py            # 两个服务一起宕 4 分钟：解除页各装各的、部分恢复不算全恢复（9 项，会停 order + payment；--negative 30 秒，会临时改 AM group_by 并还原）
python3 scripts/verify-alert-for-window.py                     # 闪断不报警、停够才报警：停 35 秒 vs 停 85 秒的对照（6 项，约 4.5 分钟，会 pause product-service；--negative 2 分钟，临时把 for 改成 1s 再还原）
python3 scripts/verify-alert-delivery-retry.py                # 接收端不在的那几十秒：投递失败留痕、起回接收端 100 秒内补投、补投的是当初那条（7 项，约 51 秒，不动任何容器；--negative 1 分 41 秒，用只回 500 的假接收端证明判据会红）
python3 scripts/verify-alert-time-format.py                  # 群文案的「开始于」时区：UTC 原串 → 北京时间 + 标注，TZ=UTC 下也不漂，别人的恢复页不许被当成我的（9 项，15 秒，不动容器）
python3 scripts/verify-sink-selfcheck.py --strict                # 群里的条数是不是真的：先推一条证明接收端真落盘，哑 sink 与自报 records 都要识破；E1 带明账判红，名单外的新欠账当场抓（8 项，3 秒，不动容器）
python3 scripts/sink_guard.py --port 9099                      # 尺子自证器单跑：往 9099 推一条哨兵，等它真落进 jsonl；端口通但不写盘就会 SystemExit（2 秒）
SINK_GUARD_FORCE_FAIL=1 python3 scripts/verify-alert-grouping.py # 反证：让尺子在推哨兵前直接失败——脚本必须红，且跑完 9099 是空的（失败前先收掉自己起的 sink）
python3 scripts/verify-alert-message-budget.py                 # 消息预算口径：头行/尾行也算进 --max-chars，长标签封顶，单条超预算给「已截断」（8 项，10 秒，不动容器）
python3 scripts/verify-alert-forward-delivery.py              # 适配器怎么回 AM：双渠道都发、业务码非 0 回 502（AM 才会重试）、部分失败点名已成功者（9 项，6 秒，不动容器）
python3 scripts/verify-alert-forward-dedupe.py                # 同一页重推：按渠道去重、只记成功、失败不挡重试（11 项，4 秒，不动容器）
python3 scripts/verify-alert-forward-dedupe-restart.py        # 重启后还记得：真杀进程再起，验去重文件（10 项，5 秒，不动容器；--dedupe-file 落盘）
python3 scripts/verify-alertmanager-config-guard.py           # 改坏配置会不会把告警改哑：reload 被拒 / 旧配置还在跑 / 通道仍能收（6 项，3 秒，会临时改 alertmanager.yml 再按字节还原）
python3 scripts/verify-alert-label-coverage.py               # 新服务上线后 application 还在不在：targets 与 label_replace 逐一对上、线上实例一致（5 项，0.3 秒，只读）
python3 scripts/verify-alert-rule-test-coverage.py           # 每条告警规则都有 promtool 用例：规则改名/漏测/阈值写成 >= 都能抓到（5 项，6 秒，只读 + 容器内 promtool）
python3 scripts/verify-alert-sink-rotate.py                   # 接收端落盘轮转：默认 8MB/留 1 份，轮转后行数不丢、keep 生效、并发无半行（6 项，2 秒，自己起 sink 不碰容器）
python3 scripts/verify-alert-latency-budget.py                # 报警有多慢：停 user-service 逐段量 scrape/for/group_wait，端到端 ≤150 秒（6 项，约 2 分 20 秒，会 pause 再 unpause 该容器）
python3 scripts/verify-alert-eval-cost.py                       # Prometheus 算规则要多久：7 组 22 条合计 5ms 量级，占周期 0.03%；配置与运行态对不上会红（5 项，0.2 秒，只读）
python3 scripts/verify-alert-storm.py                           # 往 AM 塞三十条：分组细=三十条消息，分组粗=一条只展开二十条（9 项，约 40 秒，用 9099/9100）
python3 scripts/verify-alert-blind.py --yes                     # 停 Prometheus 110s：告警还挂着、群里静默；--flip 是「服务修好了也没人知道」的反证
python3 scripts/verify-alert-watchdog.py --yes                  # 心跳 15s 一条、暂停 105s 它照来：只有注解里的评估时刻冻住（12 项，约 8 分钟，用 9099/9101；心跳按 alertname + 无 instance + 无 probe 标认领，C1 判两个间隔都在 8~60 秒，C0 验 AM 路由把带 instance 的挡在门外，C2 先量两机钟差再判）
python3 scripts/verify-alert-deadman.py --yes                   # 心跳断了谁喊人：超时报 alarm、绕过 AM 推群；A0 从容器会来的地址灌心跳（9 项，用 9100/9101/9102；B3 只数不带 probe 标的同名告警）
python3 scripts/verify-alert-guard-liveness.py --yes           # guard 自己挂了谁喊人：Prometheus 抓 /metrics，kill 后 up=0 进群（11 项，用 9100/9101，D2/D3 另起 9104；B3 按 probe 标排除探针，D3 会 pause/unpause Prometheus）
python3 scripts/verify-alert-channel-dead.py                   # 投递成功≠被看见：断掉一个渠道只它记账，另一条渠道把通知喊出来（10 项，用 9100/9112）
python3 scripts/verify-alert-escalation.py                     # 消息到了群里但没人管：11 分钟前的升级、2 分钟的不升、心跳不升、恢复后能再升、钟差与规则的 for 都进了判据、喊完还在就升第二级、记账跨重启不重喊（13 项，用 9100/9103/9113/9105）
python3 scripts/verify-alert-escalator-liveness.py             # 升级进程自己挂了谁喊人：真 kill 一次 → up=0 → 规则 firing → AM → 群 → 拉回来就不响（6 项，用 9100/9103/9113，只 kill 自己起的 pid）
python3 scripts/verify-alert-sink-liveness.py             # 账本自己哑了谁喊人：真停一次 → up=0 → 规则 firing → AM → 群；再把文件改只读造「能收不能写」（8 项，用 9099/9100/9113）
python3 scripts/verify-am-blind.py                         # AM 自己哑了谁喊人：真 pause 一次 → guard 51~84 秒内喊一声（不经过 AM）→ 恢复说一声 → Prometheus 记下了失败（6 项，用 9101/9100/9113 + AM 容器）
python3 scripts/verify-alert-silence.py                     # 静默是人的豁免：静默期 0 条、到期补 1 条、只补一次；matcher 打错就没静默住；台账上超期的静默要点名（8 项，用 9099 + AM 的 /api/v2/*）
python3 scripts/verify-silence-swallows-recovery.py                # 静默会吞掉恢复：期内自愈则 firing/resolved 都不来、到期也不补；不静默的对照必须两条都到（8 项，用 9099 + AM 的 /api/v2/*）
python3 scripts/verify-silence-scope.py                       # 静默的作用域是标签：宽静默（只写 application）会盖住三个 alertname，域外照常进群、到期各补一次；审计认宽度（8 项，用 9099 + AM 的 /api/v2/*）
python3 scripts/verify-silence-defers-escalation.py                    # 静默把债攒着：静默期里升级引擎不跟踪也不喊，到期立刻补喊一次、文案里的分钟数含静默期；域外那条当尺子（8 项，用 9103 + 9115 + AM 的 /api/v2/*）
python3 scripts/verify-escalation-tells-silence.py                    # 升级文案要说出静默那段：静默账 ≥30 秒就点名「其中约 X 在静默里」，域外不误伤；--blind-silence 反证（9 项，用 9103 + 9116 + AM 的 /api/v2/*）
python3 scripts/verify-silence-account-survives-restart.py               # 静默账跨重启：期中停引擎、到期后才起来，账仍从文件恢复、文案仍说静默；--blind-state 反证（9 项，用 9103 + 9117 + AM 的 /api/v2/*）
python3 scripts/verify-silence-not-yet.py                     # 静默还没开始：pending 期群里照喊、到点才按住、生效与到期都不补发；startsAt=now 的当尺子；--audit-only 秒级巡 pending（10 项，用 9099 + AM 的 /api/v2/*）
python3 scripts/verify-chain-coverage.py --static-only         # 链路存活覆盖静态账：6 个 job 是否有 up 规则、缺口是否带 evidence（不真起进程，几秒）
python3 scripts/verify-redis-down.py                         # Redis 停机：查询降级 + 下单 503（60 秒起，会停 redis）
python3 scripts/verify-oversell.py                           # 并发抢购：120 请求抢 20 件不超卖（45 秒）
python3 scripts/verify-feign-timeout.py                      # 下游卡住：超时与孤儿流水（50 秒，锁 15 秒）
python3 scripts/verify-reconcile.py                          # 库存对账：孤儿清理与幂等（约 60 秒）
python3 scripts/verify-pay-query.py                          # 主动查单：回调丢失与关单退款（约 160 秒）
python3 scripts/verify-close-sync.py                         # 关单与支付单同步（约 130 秒）
python3 scripts/verify-zombie-cleanup.py                     # 存量僵尸单清理：时间窗 / 不误伤 / 收敛 / 留痕（约 90 秒）
python3 scripts/verify-payment-feign-timeout.py              # payment 调 order：超时 / 预算 / 熔断 / 调度线程（约 120 秒）
python3 scripts/verify-refund-timeout.py                     # 退款渠道超时：结果未知 / 退出重试 / 人工收尾（约 60 秒）
python3 scripts/verify-refund-retry-fairness.py              # 退款重试不饿死：老单优先、刚失败的排后面（约 20 秒）
python3 scripts/verify-query-plan.py                         # 30 万行下验执行计划：四个后台任务的候选查询都必须走索引、无 filesort、取一批 < 5ms（约 5 分钟）
python3 scripts/verify-order-list-nplus1.py                  # 我的订单列表：25 单只发 1 条明细 SQL（约 15 秒）
python3 scripts/verify-stock-release-stuck.py                # 库存回补毒单的清单与手动重试（9 项，约 10 秒；--negative 几秒，验证连不上库/语句写错时的报错够用）
python3 scripts/verify-refund-unsettled.py                   # 退款悬单（UNKNOWN/FAILED）清单与收尾（约 10 秒）
python3 scripts/verify-refund-reopen.py                      # 退款 FAILED 重开并退成功（约 10 秒）
python3 scripts/verify-refund-query.py                       # 退款结果未知自动查单：成功/失败可定性，查不到/金额不一致不动（约 90 秒）
python3 scripts/verify-refund-query-alerts.py                # 查单的失效信号会响：金额不一致进 firing、停摆与误报都不许（约 135 秒，会重启 payment 与 prometheus）
python3 scripts/verify-stock-release-reopen.py               # 库存回补毒单重开并补成功（约 10 秒）
python3 scripts/verify-stock-release-quantity.py             # 库存回补按流水数量、下游挂了不标记（约 60 秒）
python3 scripts/verify-stock-release-missing-items.py        # 明细缺失不算已回补，进毒单清单（约 5 秒）
python3 scripts/verify-backlog-metrics.py                    # 四个积压指标能被抓取、规则已加载、能回落（约 3 分钟）
python3 scripts/verify-query-job-gate-metrics.py             # 暂停主动查单：指标变 1、不误报、恢复后回落（约 40 秒）
python3 scripts/verify-query-budget.py                       # 渠道调慢到 1 秒/笔，一轮必须 20 秒内被掐断（约 50 秒）
python3 scripts/verify-query-fairness.py                     # 100 笔跨窗口单连跑三轮，最老的一批必须轮到（约 70~200 秒）
python3 scripts/verify-zombie-fairness.py                    # 10 条在途单堵住队头，3 条真僵尸第二轮必须被清掉（约 40 秒）
python3 scripts/verify-mq-down.py                           # 故障注入：停 Kafka，验下单不受影响
python3 scripts/smoke.py --skip-health   # 只跑业务断言
bash scripts/verify-refund.sh            # 退款闭环：下单→取消→迟到支付→自动退款→幂等→详情可见
bash scripts/verify-callback.sh          # 支付回调：签名通过→PAID，拒伪造/重放/金额篡改
# 主动查单需要支付服务以短周期启动，见 docs/TESTING.md
bash scripts/verify-query.sh             # 回调丢失 → 反查渠道 → 补成 PAID（金额不符不认）

# 生产模式（关闭模拟支付）：支付只能走渠道回调，回归脚本会自动切换通道
# YICHEN_PAYMENT_MOCK_PAY_ENABLED=false 启动支付服务后，smoke.py 依然 26/26
```

失败项会打印实际响应体，退出码非 0，可直接接 CI。当前实跑 **26/26 通过**。

错误响应约定：响应体始终是 `Result`，HTTP 状态码与业务 `code` 语义一致——
参数类 400、未认证 401、越权 403、资源不存在 404、状态冲突 409（重复提交/已下架/库存不足）、
下游不可用 503。错误码与状态的映射集中在 `ErrorCode.getHttpStatus()`，
Feign 侧由 `FeignErrorDecoder` 优先保留下游业务码，不会把"库存不足 3001"降级成 400。

## 关键设计

### 鉴权链路

1. 前端 → 网关 `/api/auth/login`（白名单）→ 认证服务。
2. 认证服务通过 Feign 调用户服务 `/internal/users/authenticate` 校验凭证（密码散列不出用户服务）。
3. 签发 HS256 JWT（subject=userId，claims 含 username、roles），刷新令牌存 Redis，支持轮换与登出吊销。
4. 后续请求带 `Authorization: Bearer <token>`，网关先查 Redis 吊销名单（命中即 401），再验签；
   验签失败同样直接 401，不进入路由。
5. 网关把 `X-User-Id / X-Username / X-User-Roles` 下发给业务服务；业务服务同时作为资源服务器二次验签，
   并通过 `UserContextFilter` 还原 `UserContext`，业务代码不直接依赖 Spring Security。
6. 登出：删除刷新令牌，并把访问令牌的 `jti` 写入 Redis（TTL = 令牌剩余有效期），
   旧访问令牌在网关层立即失效，黑名单随过期自动清理。

### 内部接口保护

`/internal/**` 不经过网关暴露，且必须携带 `X-Internal-Key`（`InternalApiKeyFilter` 校验，常量时间比较）。
Feign 拦截器自动携带，同时透传用户令牌与 traceId。

### 一致性方案（不使用 Seata 的取舍）

下单采用"**短事务 + 补偿**"：

1. 查商品快照、计算金额（价格以服务端为准，不信任前端）。
2. 调用库存服务整单扣减（库存侧乐观锁 + 重试，宁可失败也不超卖）。
3. 本地短事务落订单与明细（`OrderPersistService`，远程调用不放在事务里）。
4. 创建支付单；任一步失败 → 立即调用库存回滚，并释放幂等键。
5. 下单成功发 `order-created` 事件（商品服务消费后累加销量，允许滞后与丢失，见
   `docs/TESTING.md` 的「事件流能不能当账看」）；支付成功后支付服务发 `payment-succeeded` 事件，
   订单服务幂等消费后置为 `PAID`。
6. 待支付超过 `yichen.order.timeout-minutes`（默认 15 分钟）由 `OrderTimeoutCloseJob` 关单并回补库存；
   关单前先查支付服务，用户已付款的单会推进成 `PAID` 而不是关掉。
7. 用户也可以主动 `POST /api/orders/{orderNo}/cancel`：只能取消自己的待支付订单，
   已支付返回 409/4002，重复取消幂等；关单与库存回补复用同一套逻辑（`OrderStockReleaseService`）。
8. 支付结果来自渠道回调 `POST /api/payments/callback/{channel}`：验签 + 时间戳窗口 + nonce 去重 +
   金额核对，条件更新 `WAIT_PAY→PAID` 后发事件；渠道流水号落 `uk_channel_trade_no` 防重发。
9. 回调可能丢失：`PaymentQueryJob` 每 60 秒反查渠道，`WAIT_PAY` 且建单超 2 分钟、渠道已收款且金额一致的
   支付单会被补成 `PAID`（与真回调撞车靠条件更新保证只生效一次）。
10. 关单后用户才付款（迟到支付）：订单服务调 `POST /internal/refunds` 建退款单，
   `t_refund` 的 `uk_order_no` 保证一单最多一笔；渠道失败由 `RefundRetryJob` 每 60 秒重试，
   3 次仍失败置 `FAILED` 转人工。验证用 `scripts/verify-refund.sh`。
11. 退款进度对用户可见：`GET /api/orders/{orderNo}` 的 `refund` 字段带出 `refundNo/status/attempts/refundTime`
   （待支付订单恒为 null，不打远程调用；列表接口为防 N+1 不查退款）。
   退款查询失败一律降级为 null，订单详情不因支付服务抖动而打不开。
12. 同一商品在一单里出现多行时，订单侧与库存侧都按 `productId` 聚合：流水以 `(order_no, product_id, type)`
   做幂等键，不聚合就会"金额按多行算、库存只扣第一行"（超卖）。聚合后按 `productId` 升序处理，
   固定加锁顺序，避免两笔交叉订单互相等锁死锁。
13. 库存缓存失效放在事务提交后（`TransactionSynchronization.afterCommit`），
   避免"删缓存 → 别的事务读到旧值写回"导致缓存挂着过期库存。

需要强一致（跨库事务）时再引入 Seata AT：`com.alibaba.cloud:spring-cloud-starter-alibaba-seata`，
在 `createOrder` 上加 `@GlobalTransactional`，并把库存/支付数据源登记为分支事务即可。

### 可观测性

- 全链路 traceId：Micrometer Tracing + `spring-boot-starter-zipkin`（Boot 4 把 tracing 自动配置拆成了独立模块，
  只引 `micrometer-tracing-bridge-otel` 不会创建上报器），Zipkin 中已能看到 7 个服务的 span。
- 每个服务暴露 `/actuator/prometheus`，Prometheus 采集后用 Grafana 看 QPS/延迟/错误率；
  本机验证时 7 个 target 全部 `up`（网关跑在 8088，`deploy/prometheus/prometheus.yml` 已按此配置）。
- 日志 pattern 已带 `traceId/spanId`，响应体里的 `traceId` 与 Zipkin 里的 trace 一致，可直接对照排查。
- 告警规则在 `deploy/prometheus/rules.yml`（随 compose 挂载）：实例掉线、5xx 占比 > 5%、
  429 持续、堆内存 > 85%、下单 P95 > 1s。HTTP 直方图已在各服务开启（`percentiles-histogram`），
  否则 Prometheus 只有 count/sum/max，算不出 P95。
- 告警投递已打通：规则命中 → Alertmanager（9093）分组 → webhook 推给接收端。本地接收端是
  `scripts/alert-sink.py`（落盘 `/tmp/yichen-alerts.jsonl`），`scripts/verify-alert.sh` 会停掉
  inventory 实测一遍 firing 与 resolved。换飞书/钉钉只改 `deploy/alertmanager/alertmanager.yml`
  的 receiver，但两家机器人的报文格式与 Alertmanager 不同，需要一个适配层。
- Grafana 看板靠 provisioning 注入（`deploy/grafana/`），容器起来就有「Yichen 服务概览」：
  在线实例、总 QPS、5xx 比例、429 速率四个数字，加各服务 QPS / P95 / 堆内存 / 实例存活四张图，
  告警触发时图上会有标注。不用手工点，改 JSON 后重启 grafana 生效。

## 版本与升级注意

- **Gateway 5.x 换了坐标与配置前缀**：`spring-cloud-starter-gateway-server-webflux`，
  配置树为 `spring.cloud.gateway.server.webflux.*`，旧的 `spring.cloud.gateway.routes` 不生效。
- **Boot 4 默认 Jackson 3**：包名 `tools.jackson.databind`，不要误引 Jackson 2 的 `ObjectMapper`。
- **三方库需与 Boot 4.0 基线对齐**：MyBatis-Plus 用 `mybatis-plus-spring-boot4-starter`（3.5.17），
  springdoc 用 3.0.x；升到 Boot 4.1+ 时同步换 3.1.x / MP 3.5.18+。
- **Spring Cloud Alibaba 2025.1.0.0 官方基线是 Boot 4.0.0**，因此本工程整体锁定 Boot 4.0.10，
  与 Cloud 2025.1.5 的"支持版本"一致，避免三方组件错位。
- **Nacos 3.x 即使关闭鉴权也要求 `NACOS_AUTH_TOKEN`**，否则容器启动即退出（compose 已填开发用固定值）。
- **初始化 SQL 必须显式 `SET NAMES utf8mb4`**：MySQL 官方镜像的 entrypoint 用默认字符集导入，
  脚本里不声明会把中文写成双重编码（库里存成 `æœºæ¢°é”®ç›˜`）。改表字符集没用，要从导入端修。
- **Kafka 生产者要设 `max.block.ms`**：Broker 不可用时 `send()` 默认会阻塞到 60s 才失败，
  下单接口会被拖成网关 504。样例配置设成 2s，失败只丢事件、不影响主流程。
- **Boot 4 的 tracing 需要 `spring-boot-starter-zipkin`**：`micrometer-tracing-bridge-otel` +
  `opentelemetry-exporter-zipkin` 在老版本够用，Boot 4 拆模块后不引 starter 就没有上报器，Zipkin 里会一直是空的。
- **已有库升级要补唯一索引**：`t_inventory_log` 由 `idx_order_no` 改为 `uk_order_product_type(order_no, product_id, type)`，
  这是扣减/回滚幂等的闸门；老库需手工执行：

  ```sql
  ALTER TABLE t_inventory_log
      ADD UNIQUE KEY uk_order_product_type (order_no, product_id, type),
      DROP INDEX idx_order_no;
  ```

  执行前先确认没有重复数据：`SELECT order_no, product_id, type, COUNT(*) c FROM t_inventory_log GROUP BY 1,2,3 HAVING c > 1;`

- **支付单表也要补唯一索引**：`t_payment` 由 `KEY idx_order_no` 改为 `UNIQUE KEY uk_order_status(order_no, status)`，
  保证"一个订单最多一个待支付单"，并发建单靠它兜底（应用层只重试，不抢锁）：

  ```sql
  ALTER TABLE t_payment
      ADD UNIQUE KEY uk_order_status (order_no, status),
      DROP INDEX idx_order_no;
  ```

- **订单表要加关单字段**：超时关单用 `stock_released` 记录库存是否已回补，`release_attempts` 限制重试次数：

  ```sql
  ALTER TABLE t_order
      ADD COLUMN stock_released   TINYINT NOT NULL DEFAULT 0 COMMENT '库存是否已回补：0-否 1-是' AFTER remark,
      ADD COLUMN release_attempts INT     NOT NULL DEFAULT 0 COMMENT '库存回补失败次数，超过阈值转人工' AFTER stock_released,
      ADD KEY idx_status_create (status, create_time);
  ```

  加完建议重启订单服务：`ORDER_TIMEOUT_MINUTES` 可覆盖默认 15 分钟超时。

## 文档

- `docs/architecture.md`：分层规则、依赖方向、错误契约、扩展点、生产化清单
- `docs/TESTING.md`：测试分层与写法约定
- `docs/CHANGELOG.md`：按轮次记录的缺陷与修复（含升级 SQL、验证方式）
