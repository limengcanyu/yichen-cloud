# 架构说明

## 分层与依赖方向

```
                    ┌──────────────┐
   client ────────▶ │  yichen-gateway  │  鉴权 / 路由 / CORS / 限流 / 熔断
                    └──────┬───────┘
                           │ lb://
        ┌──────────────────┼──────────────────┐
        ▼                  ▼                  ▼
  yichen-auth       yichen-order-service   yichen-product-service
        │                  │                  │
        │ Feign            │ Feign            │
        ▼                  ▼                  ▼
  yichen-user-service  yichen-inventory-service  yichen-payment-service
        │                  │                  │
        ▼                  ▼                  ▼
      MySQL              MySQL              MySQL
        └────────── Redis / Kafka（事件） ──────────┘
```

依赖规则（违反即视为架构缺陷）：

1. **只能向下依赖**：`services/platform → api → common`，`common` 之间按"core → 具体能力"单向依赖。
2. **`yichen-common-core` 零框架依赖**，不允许出现 Spring Web / MyBatis / Redis 相关类，保证网关与服务都能复用。
3. **服务之间不共享数据库**，跨服务只通过 Feign（同步）或 Kafka（异步）交互，数据一致性靠事务消息/补偿。
4. **服务不直接依赖其他服务的实现模块**，只依赖 `yichen-api` 中的契约（接口 + DTO）。
5. **业务模块不写安全基础设施**，鉴权、内部密钥、上下文还原统一在 `common-security*`。

## 模块职责

| 模块 | 职责 | 不该做什么 |
| --- | --- | --- |
| yichen-common-core | 统一响应 `Result`、错误码、`BizException`、`LoginUser/UserContext` | 引入 Web/DB 依赖 |
| yichen-common-web | 全局异常、traceId 兜底、OpenAPI 元信息 | 业务校验、权限判断 |
| yichen-common-security | JWT 签发/解析（HS256），网关与服务共用 | 触碰 Servlet API |
| yichen-common-security-web | 资源服务器、内部密钥守卫、`UserContext` 还原 | 具体角色的授权规则 |
| yichen-common-data | MyBatis-Plus 插件、审计字段填充、分页转换 | 业务 SQL |
| yichen-common-cache | Redis 读写、键规范、幂等标记、轻量锁 | 缓存业务决策 |
| yichen-common-mq | 事件信封、主题常量、Kafka 发布与解码 | 具体消费者逻辑 |
| yichen-common-openfeign | 令牌/密钥/traceId 透传、统一错误解码 | 定义业务接口 |
| yichen-api | Feign 接口、DTO、事件负载、降级工厂 | 任何实现逻辑 |
| yichen-platform | 网关、认证等平台能力 | 业务数据 |
| yichen-services | 领域服务，一服务一库 | 跨库写 |

## 请求链路（下单为例）

1. `POST /api/orders` → 网关查 Redis 吊销名单 + 验签 JWT → 注入 `X-User-Id` 等头 → `lb://yichen-order-service`（StripPrefix=1）。
2. 订单服务资源服务器二次验签 → `UserContextFilter` 写入 `UserContext`。
3. 幂等键命中检查（Redis `SET NX`）。
4. Feign → 商品服务取快照（`/internal/products/{id}`，携带内部密钥）。
5. Feign → 库存服务整单扣减（乐观锁 + 重试）。
6. 本地短事务写 `t_order` / `t_order_item`。
7. Feign → 支付服务建支付单（同一订单复用未支付单）。
8. Kafka 发送 `order-created`（失败不阻断主流程，由对账兜底）。
9. 任一步异常 → 库存回滚（带幂等闸门）+ 释放幂等键，异常由全局处理器翻译成 `Result`，HTTP 状态码与 `code` 语义保持一致。

## 错误契约

| 层次 | 规则 |
| --- | --- |
| 响应体 | 始终是 `Result{code,message,data,traceId,timestamp}`，前端按 `code` 分支 |
| HTTP 状态 | 与 `code` 对齐：业务码 1xxx/2xxx/3xxx/4xxx/5xxx 由 `ErrorCode.getHttpStatus()` 映射（不存在 404、已下架/库存不足/重复提交 409），参数类 400，认证 401，越权 403 |
| 全局出口 | `GlobalExceptionHandler` 返回 `ResponseEntity`，未知路径走 404 而不是 500 |
| Feign 解码 | `FeignErrorDecoder` **优先保留响应体里的业务码**（库存不足 3001 不能降级成 400），响应体为空时按 HTTP 状态兜底 |
| 熔断降级 | `fallbackFactory` 只在基础设施失败（宕机/超时）时给"服务暂不可用"，业务错误（`code >= 1000`）原样上抛，见 `BizExceptions.isBusiness` |

## 登录态与令牌吊销

| 环节 | 实现 |
| --- | --- |
| 登录 | 认证服务 Feign 调 `/internal/users/authenticate`，用户服务做 BCrypt 校验，散列不出库 |
| 签发 | `JwtTokenService` 用 HS256 签发，claims：`sub`(userId)、`username`、`roles`、`jti` |
| 刷新 | 刷新令牌存 Redis（一次一换），旧令牌复用会直接 401 |
| 校验 | 网关：吊销名单 + 验签；业务服务：资源服务器二次验签，`UserContextFilter` 还原上下文 |
| 登出 | 删刷新令牌 + 把 `jti` 写入 `yichen:auth:revoked:{jti}`，TTL = 剩余有效期 |

访问令牌是自包含的，无法"撤回"，所以吊销名单是必要的补偿手段：写一次 Redis、读一次 Redis，
代价可接受；黑名单键带 TTL，不会无限增长。若要多级缓存，可加 Caffeine 本地缓存并把 TTL 压到分钟级。

## 一致性策略

| 场景 | 方案 |
| --- | --- |
| 下单扣库存 | 先扣库存 → 落单 → 建支付单，失败立即补偿回滚 |
| 扣减/回滚幂等 | `t_inventory_log` 唯一索引 `(order_no, product_id, type)`：先插流水再改库存，重复请求命中唯一键直接跳过；回滚前校验必须有 DEDUCT 流水，防伪造回补 |
| 支付结果入口 | 渠道回调 `POST /payments/callback/{channel}`：验签（HMAC-SHA256 + 时间戳 ±5 分钟）→ 非 SUCCESS 直接确认 → nonce 去重 → 金额核对 → 条件更新；`mock-pay` 只作本地调试，记为 `MOCK_MANUAL` |
| 支付成功通知订单 | Kafka 事件，消费端"先查幂等标记、后写标记"；事件在支付事务**提交后**发送，避免双写不一致 |
| 回调丢失 | `PaymentQueryJob`（支付侧）每 60 秒反查渠道：`WAIT_PAY` 且建单超 2 分钟的单子，渠道已收款且金额一致才推进；与真回调撞车靠条件更新保证只生效一次 |
| 消费失败 | 固定间隔重试 2 次（共 3 次），仍失败投递 `<topic>.DLT`；业务结论（订单不存在/状态非法）直接确认消费并记 error，不进重试循环 |
| 事件丢失 | `PaymentReconcileJob` 每 60 秒捞"建单超 2 分钟仍未支付"的订单，按订单号问支付服务要真实状态，已支付则补齐（`markPaid` 幂等）；单次执行内以 id 游标连续补最多 10 批（500 单）/ 20 秒，避免吞吐被锁在"50 单/分钟"追不上下单速度 |
| 支付建单并发 | `uk_order_status(order_no,status)` 唯一索引兜底，撞键后在新事务里回查重试（不在同一事务里回查，避免读不到对方未提交的行） |
| 订单超时关单 | `OrderTimeoutCloseJob`（60 秒一轮）扫"超过 `timeout-minutes` 仍未支付"的订单；关单前先查支付服务，已付款的推进成 `PAID`，只有确认没付款才关单；关单后回补库存，失败按 `release_attempts` 重试，超 5 次转人工 |
| 关单与支付撞车 | 关单用条件更新 `WHERE status='PENDING_PAYMENT'`，0 行说明已被推进；若支付事件晚于关单到达，消费端识别 `CANCELLED` 并调 `RefundClient` 建退款单（`t_refund` 的 `uk_order_no` 保证一单最多一笔） |
| 退款执行与重试 | 渠道调用在事务外，失败累加 `attempts` 并置 `REFUNDING`；`RefundRetryJob` 每 60 秒重试，3 次仍失败置 `FAILED` 转人工；已退款再执行直接返回，不会退两次 |
| 退款对用户可见（读模型） | 详情接口按 `refundOf` 聚合支付侧快照，查询失败降级为 null，不拖垮订单详情；待支付订单不发远程调用；列表接口不聚合，避免 N+1。读模型不落库，状态始终以支付侧为准，不存在"展示状态与服务端状态不一致" |
| 用户取消订单 | `POST /orders/{orderNo}/cancel`：校验归属 → 条件更新 `PENDING_PAYMENT→CANCELLED` → 回补库存；已支付拒绝（409/4002），重复取消幂等；与超时关单共用 `OrderStockReleaseService` |
| 死信处理 | 重试耗尽进 `<topic>.DLT`；`scripts/replay-dlt.sh` 把消息投回原 topic，消费端按 eventId 幂等，重复重放不会重复入账 |
| 重复提交 | `X-Idempotency-Key` + Redis SET NX，失败释放 |
| 库存并发 | MyBatis-Plus `@Version` 乐观锁，失败重试 3 次后报冲突 |
| 库存扣减原子性 | 入参先按 `productId` 聚合（流水以 `(order_no, product_id, type)` 做幂等键，重复行不聚合就会"算多行、扣一行"），再按 `productId` 升序加锁；整单在一个事务里扣，任一商品不足全单回滚 |
| 库存缓存一致性 | 缓存失效挂在 `TransactionSynchronization.afterCommit`，提交后再删；事务内删会让并发读把旧值写回并缓存 5 分钟 |
| 库存可追溯 | `GET /internal/inventory/logs/{orderNo}` 返回该订单的 `DEDUCT`/`ROLLBACK` 流水，与幂等闸门是同一批数据，排查不用进库 |
| 需要强一致时 | 引入 Seata AT（`@GlobalTransactional`），或改为本地消息表 + 定时补偿 |

## 订单状态流转

```
PENDING_PAYMENT ──支付成功事件──> PAID
        │
        ├──超时（默认 15 分钟）/ 用户取消──> CANCELLED（回补库存）
        │
        └──关单后支付事件才到──> 保持 CANCELLED，自动建退款单 ──> REFUNDED
```

三条不变式：

1. 只有 `PENDING_PAYMENT` 能流转，所有状态变更都是条件更新（`WHERE status='PENDING_PAYMENT'`），
   影响 0 行即放弃，不靠"先查后改"。
2. 卡在 `CANCELLED` 的库存回补由 `stock_released` 追踪，失败按 `release_attempts` 重试，超过 5 次转人工。
3. 库存回补永远幂等：`(order_no, product_id, type)` 唯一索引，重复调用不会多加。
4. 退款的终态只有"退成功"或"转人工"两个出口：`REFUNDING` 迟早被 `RefundRetryJob` 推进或打上 `FAILED`，
   不存在"静静停在中间态"的退款单。

### 退款不会改订单状态

`t_order.status` 只有上面三种取值。**全额退款后订单仍是 `PAID`**——退款在支付服务、订单在订单服务，
跨服务写状态要额外引入"调用失败谁补"的问题，收益不抵风险。所以让订单详情额外返回一个推导值：

```
settlementStatus = f(status, refund)     # refund 为实时查询的退款快照
  PENDING_PAYMENT                        → UNPAID
  PAID    + 无退款 / REFUNDING / FAILED   → PAID
  PAID    + REFUNDED 且金额 = 订单金额     → REFUNDED
  PAID    + REFUNDED 且金额 < 订单金额     → PARTIALLY_REFUNDED
  CANCELLED + 无退款                       → CLOSED
  CANCELLED + REFUNDED                    → REFUNDED
```

只认 `REFUNDED`：钱没出去之前不能提前报"已退款"。列表接口不查退款（避免 N 次远程调用），
列表里的 `settlementStatus` 不含退款信息，需要准确值要查详情。

另一个已知限制：`t_refund` 上 `uk_order_no` 唯一，**部分退款只能做一次**，退 100 之后剩下的金额退不了
（`create` 会幂等返回已有退款单）。要做分次退款得先改唯一键为 `(order_no, refund_no)` 之类，
再补累计金额校验，属于独立改动。

## 限流

网关用 Sentinel 的网关适配器，规则在 `GatewayRateLimitConfiguration` 里以代码形式加载（开箱即生效）：
`yichen-auth` 10 QPS（挡暴力破解）、`yichen-order-service` 50、`yichen-payment-service` 30，按路由维度统计。
被限流时返回 `429` + `{"code":429,"message":"触发网关限流，请稍后重试"}`（`spring.cloud.sentinel.scg.fallback` 配置）。

规则源要从本地切到 Nacos：加 `spring-cloud-alibaba-sentinel-datasource` + `sentinel-datasource-nacos`，
配置 `spring.cloud.sentinel.datasource.gw-flow.*` 指向网关流控规则 Data ID，代码里的兜底规则会被覆盖。
服务级限流再加 `@SentinelResource`。

## 扩展点

- **回调证书体系**：当前用渠道共享密钥做 HMAC；接微信/支付宝时要换成各自的证书/公钥验签（`PaymentCallbackSigner` 换成策略接口即可），
  并把签名算法版本号纳入待签串，方便渠道轮换密钥。
- **真实查单接口**：`ChannelQueryGateway` 目前是内存模拟实现；接真实渠道时换成调用渠道查单 API 的实现，
  并按渠道做限流（查单是主动打对方接口，别把对方打挂），`PaymentQueryJob` 不用改。
- **消费者启动与 MQ 解耦**：`@KafkaListener` 的 consumer 在上下文启动阶段就解析 `bootstrap.servers`，
  主机名无法解析时会抛 `ConfigException` 直接让应用起不来。现已改为 `spring.kafka.listener.auto-startup=false`
  + `KafkaConsumerStarter` 在应用就绪后启动、失败重试（以 `isRunning()` 为判据），Kafka 恢复后自动接上。
  仍待处理：新 consumer 要等旧成员 `session.timeout.ms` 过期才能完成 rebalance，重启后有约 45 秒消费空窗。
- **退款建单的可靠投递**：订单侧调 `RefundClient` 失败只留 ERROR 日志，靠人工补。正式方案应改为本地消息表 + 定时补发，
  或直接用事务消息，把"订单关单"和"退款单落地"做成最终一致。
- **退款列表与通知**：现在只有订单详情带退款快照；需要"我的退款"独立列表页时，应在支付服务加 `GET /api/refunds?page`，
  顺带做退款状态变更消息（`refund-succeeded`），短信/站内信才能主动通知用户，而不是等用户来看。
- **分布式事务**：`yichen-order-service` 加 Seata starter 与 `@GlobalTransactional`，注册中心与配置中心无需改动。
- **多环境配置**：Nacos 命名空间隔离（`NACOS_NAMESPACE` 环境变量），本地无 Nacos 也能启动。
- **认证升级**：JWT 换 RS256 只需替换 `JwtTokenService` 的 KeySource，其他代码不动；需要 OAuth2 授权码模式时再加 Spring Authorization Server。
- **可观测**：已埋 traceId 与 Prometheus 指标与 5 条告警规则；需要日志聚合时把 logback 输出改为 JSON，接入 Loki/ELK。
- **告警投递**：`rules.yml` 目前只定义规则，没有 Alertmanager；接钉钉/飞书需要加 alertmanager 并把 `alerting.alertmanagers` 指过去。

## 生产化检查清单

- [ ] **关闭模拟支付**：`yichen.payment.mock-pay-enabled=false`（该入口绕过验签，等于"谁都能把订单点成已支付"）
- [ ] 替换 `JWT_SECRET`、`INTERNAL_API_KEY`、`PAY_CALLBACK_SECRET_*`、数据库密码为环境变量/密钥管理服务
- [ ] Nacos 开启鉴权，使用独立命名空间；网关白名单收敛到具体域名
- [ ] 网关与各服务开启 `management.tracing.sampling.probability` 采样（0.05~0.1）
- [ ] 数据库连接池、超时、Feign 重试与熔断阈值按压测结果调整
- [ ] 补充补偿任务：超时未支付关单、库存回滚失败对账、消息发送失败重投
- [ ] 接入统一日志平台与告警（5xx、熔断打开、消费堆积）
- [ ] 镜像化部署：各服务加 Dockerfile，K8s 探针指向 `/actuator/health/liveness|readiness`
