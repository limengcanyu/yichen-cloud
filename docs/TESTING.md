# 测试规范

## 分层

| 层次 | 范围 | 工具 | 要求 |
| --- | --- | --- | --- |
| 单元测试 | 纯逻辑：金额计算、状态机、转换器、幂等判断 | JUnit 5 + AssertJ + Mockito | 毫秒级，无 Spring 上下文 |
| 切片测试 | Controller 参数校验与异常映射 | `@WebMvcTest` / `MockMvc` | Mock 掉 Service |
| 集成测试 | Mapper + 事务 + 乐观锁 | Testcontainers(MySQL) 或 H2 | 覆盖并发扣减、逻辑删除 |
| 契约测试 | Feign 接口与提供方一致性 | 提供方 `@WebMvcTest` 校验路径/字段 | 接口变更必须同时改两边 |

## 命名与结构

- 类名：`{被测类}Test`，放在与被测类相同的包下。
- 方法名：`should_{期望行为}_when_{条件}`，例如 `should_throw_when_stock_not_enough`。
- 每个测试只断言一个行为点；异常断言用 `assertThatThrownBy`。

## 必须覆盖的场景

1. 库存扣减：不足、并发冲突重试、回滚。
2. 下单：重复幂等键、商品下架、任一远程调用失败后的补偿。
3. 支付回调：重复消费幂等、状态非法。
4. 鉴权：无 token、过期 token、角色不足。
5. 全局异常：参数校验失败返回 400，业务异常返回业务码 + 对应 HTTP 状态（409/404 等）。
6. 错误契约：`FeignErrorDecoder` 保留下游业务码、响应体为空时按状态兜底；`BizExceptions.isBusiness` 只上抛业务码。
7. 消息可靠性：消费幂等（`markPaid` 条件更新）、业务异常不重试、重试耗尽进 DLT、对账补偿能补齐丢失的事件。
8. 支付并发：唯一键冲突后重试返回同一支付单，不出现 500。
9. 超时关单：待支付超时后关单并回补库存；已付款的订单不能被关；支付状态查不到时宁可不关。

## 运行

```bash
mvn verify      # 格式校验 + 静态检查 + 单测，与 CI 完全一致；提交前跑这个
mvn test        # 只跑单测（当前 128 个）
mvn spotless:apply                                      # 格式不合规时自动修
mvn -pl yichen-services/yichen-inventory-service test   # 单模块
```

格式或静态规则报错时：`mvn spotless:apply` 能自动修的直接修掉；Checkstyle 报的（空 catch、
字符串 `==`、漏花括号）需要手工改代码。规则文件在 `config/checkstyle/`。

## 起停服务

改完代码要重启受影响的服务才有意义（`mvn install` 只覆盖 jar，运行中的进程仍持旧代码）。
别再手敲 `jps` + `kill` + `nohup`，用脚本：

```bash
scripts/stop-all.sh                     # 全部停（约 8 秒）
scripts/start-all.sh                    # 全部起（约 47 秒，含健康等待）
scripts/stop-all.sh order payment       # 只停这两个
scripts/start-all.sh order payment      # 只起这两个
```

脚本的行为约定，写测试/写文档时都按这个来：

- 日志固定在 `/tmp/run-<jar 名>.log`，pid 在 `.run/`；查问题先看日志尾部，脚本失败时它自己会打；
- 判定顺序是**先认进程、再认端口**：用 `jps -l` 按 jar 路径找自己的进程，找到且健康→`[SKIP]`、
  找到但不健康→`[WAIT]`（当作正在启动，继续等）、找不到且端口被占→`[CONFLICT]`（打印占用进程）。
  这样"服务正在启动、端口刚开"的窗口里重复执行不会拉起第二个进程；
- 端口用 `lsof -iTCP:<port> -sTCP:LISTEN` 判断，不用 `/dev/tcp` 自己去连——后者在刚监听的瞬间会误判；
- 已有进程实际监听的端口与期望不一致时（例如改了 `GATEWAY_PORT` 但旧网关还在），直接报 `[PORT]`
  并提示先 stop，不会白等到超时；
- `stop-all.sh` 会列出**全部**同名 jar 进程一起停，多个时打印"有多个进程（pid a b），一并清理"；
- 健康检查看 `/actuator/health` 是否为 200，不看日志里有没有 "Started Application"——
  日志出现 Started 之后仍可能因为 Nacos/Kafka 注册失败而不可用；
- 停服务默认 3 秒后强杀：这套服务在本机对 SIGTERM 无响应（`kill` 返回 0 但进程不退、
  日志无 shutdown 记录），想等优雅停机用 `GRACE_TIMEOUT=30`。

## 集成测试建议

依赖外部中间件的测试不要放进默认 `test` 阶段，使用 `@Tag("integration")` 隔离：

```bash
mvn test -Dgroups=integration
```

MySQL 用 Testcontainers（`mysql:8.4`）与 `deploy/sql/01-schema.sql` 初始化，避免测试依赖本地环境。

## 接口级回归

单元测试只覆盖到类，跨服务的真实行为靠 `scripts/smoke.py`：

```bash
python3 scripts/smoke.py
```

26 项断言，覆盖 7 个端口健康、登录/错误密码/无效令牌、下单扣库存、支付后转 PAID、
他人订单 403、普通用户查列表 403、商品不存在 404/2001、超量下单 409/3001、
重复幂等键 409/4003、取消订单与库存回补、已支付不能取消、不能取消他人订单、
退款可见性，以及库存一致性（同一商品多行合并扣减 + 流水可查）。

库存那两项是回归防线：**同一商品两行 1+2，金额按 3 件算、库存必须也扣 3 件**。
这条曾经真的错过（流水幂等键把第二行当重试跳过），日志上看不出任何异常，
只有断言"库存差额 == 明细数量"才抓得到。

退款三项的前置状态用内部接口 `POST /internal/refunds` 在"已支付"订单上造一笔售后单——
内部接口不走网关（`/internal/**` 无路由），脚本直连 8205 并带 `X-Internal-Key`，
可用 `--internal-base` 覆盖；断言本身全部走用户态接口，不碰数据库。

改动接口契约后必须重跑；新增接口时在同一脚本里加断言，不要只靠手工 curl。

## 两种支付模式都要跑一遍

本地默认 `yichen.payment.mock-pay-enabled=true`，`scripts/smoke.py` 用它把订单点成已支付。
上线前必须验证关闭后仍然跑得通：

```bash
YICHEN_PAYMENT_MOCK_PAY_ENABLED=false \
  MYSQL_PORT=3307 java -jar yichen-services/yichen-payment-service/target/*.jar
```

此时 `mock-pay` 返回 403/403，`smoke.py` 会自动改用带签名的回调通道，仍然是 26/26；
`verify-callback.sh` 也仍然 9/9。**如果关掉开关后回归开始变红，说明某条链路的支付依赖了 mock-pay，
属于必须修的耦合。**

## 主动查单怎么验

回调丢失是"必然会发生"的故障，不是边缘情况。验证要构造"付了钱但回调没来"：

```bash
# 支付服务用短周期启动，否则要等默认 2 分钟 + 60 秒
YICHEN_PAYMENT_QUERY_STALE_MINUTES=0 YICHEN_PAYMENT_QUERY_INTERVAL=15s \
  YICHEN_PAYMENT_QUERY_INITIAL_DELAY=10s MYSQL_PORT=3307 java -jar yichen-services/yichen-payment-service/target/*.jar
bash scripts/verify-query.sh
```

7 项断言：下单不支付 → 调 `POST /internal/mock-channel/trades/{paymentNo}` 模拟"渠道已收款但不回调" →
40 秒内支付单转 PAID、渠道流水号落库、订单转 PAID；另外两笔分别验证"渠道没付款"和"渠道金额不符"
都保持 `WAIT_PAY`，不会被查单误判。

验证完记得恢复默认参数重启，否则 `stale-minutes=0` 会让所有待支付单每 15 秒被查一次。

## 支付回调怎么验

回调是外部可以随意构造的请求，光有单测不够，要真发一次请求看它拒绝什么：

```bash
scripts/verify-callback.sh          # 默认商品 1001
```

9 项断言：下单（不支付）→ 用模拟渠道密钥做 HMAC-SHA256 签名 → 不带 JWT 打网关回调接口 →
支付单转 `PAID`、渠道流水号落库 → 订单 15 秒内转 `PAID` →
同 nonce 重放 409/5008、新 nonce 重复通知 `duplicated=true`、坏签名 401/5006、
金额改小 409/5007、10 分钟前旧通知 401/5006。

签名口径（渠道侧照着实现）：`channel\npaymentNo\nchannelTradeNo\namount\nstatus\ntimestamp\nnonce`，
金额固定两位小数，密钥取 `PAY_CALLBACK_SECRET_MOCK`（默认 `yichen-callback-secret-mock`）。

## 退款闭环怎么验

退款涉及"订单已关、钱已到账"这种反直觉状态，靠单测只能验证分支，链路要用脚本跑：

```bash
scripts/verify-refund.sh            # 默认商品 1001
scripts/verify-refund.sh 1003       # 指定商品
```

9 项断言：登录 → 下单 → 取消（库存回补）→ 把支付单改成 `PAID` 模拟渠道已扣款 →
投递 `PAYMENT_SUCCEEDED` → 等订单侧自动建退款单 → 调 `mock-refund` → 再调一次验证幂等 →
**断言用户视角能看到退款**（`GET /api/orders/{orderNo}` 返回 `CANCELLED` 且 `refund.status=REFUNDED`）。
脚本会直接读写 `t_payment` / `t_refund`，只用于本地环境。

最后那条断言是刻意加的：前面几条都在验"系统内部状态对"，只有这条能证明**用户查得到**。
内部全绿而详情页空白，是最容易被漏掉的一类缺陷。

验证失败重试链要单独起支付服务：

```bash
YICHEN_REFUND_MOCK_FAIL_TIMES=1 YICHEN_REFUND_RETRY_INTERVAL=20s \
  java -jar yichen-services/yichen-payment-service/target/*.jar
```

首次退款失败会落 `attempts=1 / REFUNDING`，一个周期后自动转 `REFUNDED`。

## 退款怎么验：金额、并发、重试

`verify-refund.sh` 走的是"订单已关、钱已到账"那条路，它自己会构造退款金额，
所以**看不出"金额传大了会怎样"**——而这正是最容易漏的地方。

```bash
python3 scripts/verify-refund.py                    # 默认 1001
python3 scripts/verify-refund.py --product 1002
```

16 项断言，6 组场景：

| 场景 | 断言 |
| --- | --- |
| 对 399 的支付单退 499 | 409，且 `by-order` 查不到退款单（不能先建再拦） |
| 全额退款 | 200 → `REQUIRED` → 手动 `mock-refund` → `REFUNDED` |
| 同一订单重复建 | 200 且返回同一个 `refundNo` |
| 部分退款 0.01 | 200 → `REFUNDED`，金额仍是 0.01 |
| 并发执行同一张单（20 线程） | 全部 200、最终 `REFUNDED`、**渠道只被调用 1 次** |
| 金额 0 / -5 | 400（`@Valid` 拦住，不落到业务层） |

脚本用 `mock-refund` 手动推进状态机，不等 `RefundRetryJob` 的 60 秒，整个跑完二十来秒。

### 退款完成之后，订单显示什么

上面验的是退款单本身。还有一层：**钱退出去了，订单状态变了没有**。

`t_order.status` 只有 `PENDING_PAYMENT / PAID / CANCELLED` 三种取值，全额退款后它仍然是 `PAID`——
只看这个字段，用户会以为退款没成功。所以订单详情额外返回 `settlementStatus`，由 `status` 加实时退款快照推导。

验法（三种场景，同一套动作）：

```bash
# 每单：下单 → 支付回调 → 建退款 → 等 REFUNDED → 查订单详情
# 场景 A：退款金额 = 订单金额
# 场景 B：退款金额 < 订单金额（如 399 退 100）
# 场景 C：不退款，只支付
```

期望：

| 场景 | `status` | `settlementStatus` |
| --- | --- | --- |
| C 只支付 | PAID | PAID |
| B 部分退款 | PAID | PARTIALLY_REFUNDED |
| A 全额退款 | PAID | REFUNDED |

两个容易踩的点：

**一、退款单不会立刻变 `REFUNDED`。** 建单只写到 `REQUIRED`，真正调渠道是 `RefundRetryJob`
每 60 秒一轮（`initial-delay` 50s）。轮询最多要等 110 秒，等 30 秒就断言"退款没执行"会误判。
要快就直接调 `POST /internal/refunds/{refundNo}/mock-refund`。

**二、列表接口不查退款。** 为避免每单一次远程调用，`myOrders` 不填 `refund`，
因此列表里的 `settlementStatus` 不含退款信息、仍是 `PAID`。要断言结算状态必须查详情。

### 这条用例证明过什么

加之前，对一笔 399.00 的支付单请求退 499.00 返回 **200**，退款单被建出来；
`RefundRetryJob` 下一轮把它推进到 `REFUNDED`，`MockRefundGateway` 还记了"渠道退款成功"。
也就是说少这道校验，多退的钱会真的出账。

加之后同一个请求返回 409，消息里带两边金额：`退款金额 499.0 超过支付金额 399.00`。

### 并发那条为什么必须数日志

金额、状态这些断言都能从接口和数据库读出来，但**重复打款读不出来**：
20 个线程同时执行同一张退款单，数据库里仍然只有一条记录、状态 `REFUNDED`、金额正确，
接口全部 200——看上去完美。

只有渠道侧的日志能说明真相：修复前 20 并发打出 10 条「渠道退款成功」，等于退了 10 份钱。
所以脚本用 `docker logs` 数这个字符串，参数 `--payment-container` 指定容器名，
传空则跳过这条断言（在没有 docker 的环境里不会误判成失败）。

这条断言的成本是 1 秒，但它是唯一能抓住重复打款的检查。

### 失败重试也要验，否则"修并发"可能把重试堵死

加了执行租约之后，如果失败时不释放，退款单会卡 60 秒才能被重试——并发是修好了，
可用性却坏了。用环境变量把渠道配成"前 2 次失败"来验：

```bash
cd deploy
YICHEN_REFUND_MOCK_FAIL_TIMES=2 YICHEN_REFUND_RETRY_INTERVAL=10s \
  MYSQL_PORT=3307 docker compose up -d payment-service
```

建单 → 手动执行一次（失败）→ 观察 `attempts` 与状态：

| 时间 | 状态 | attempts |
| --- | --- | --- |
| 首次执行 | REFUNDING | 1 |
| +10s | REFUNDING | 2 |
| +15s | REFUNDED | 2 |

跑完记得恢复：`MYSQL_PORT=3307 docker compose up -d payment-service`（不带变量就是默认 0 次失败）。

### 只守上界，不守"必须全额"

部分退款（`0.01` 对 `399.00`）是合法路径，用例单独覆盖了它。
之所以不需要处理"多次部分退款累加超退"，是因为退款单按 `order_no` 唯一，
一个订单最多一张退款单，重复调用是复用而不是新建。

## 支付回调在 Kafka 挂掉时怎么验

这不是一个独立脚本，做对照实验即可：

```bash
cd deploy && MYSQL_PORT=3307 docker compose stop kafka
# 此时下单 + 发一次支付回调（下单/回调怎么拼见 verify-refund.py 里的 create_paid_order）
cd deploy && MYSQL_PORT=3307 docker compose start kafka
```

连做两次的原因：producer 缓存着元数据时第一次 `send()` 可能直接进累加器，
第二次才会真等 `max.block.ms`。两次都 200 才算稳。

修复前这里返回 **500**（`TimeoutException` 冒到全局异常处理），修复后 200、0.55s。
支付单状态仍是 `PAID`，日志里出现"支付成功事件发送失败"——事件丢了，但这次支付是成功的。

判断标准很明确：**回调只要 200 就说明渠道不用重试**；返回 500 会让渠道无限重试一个早已处理完的支付。

## 告警怎么验

告警"规则写好"不等于能用，要看它真的推到接收端。整条链路：

Prometheus 规则命中 → Alertmanager 分组 → webhook 推给接收端

一条命令跑完（13 项，约 2 分钟）：`scripts/verify-alert.sh`

它做的事：

1. 检查 Prometheus / Alertmanager 就绪，inventory 当前 `up=1`；
2. 起本地接收端 `scripts/alert-sink.py`（默认 9099，落盘 `/tmp/yichen-alerts.jsonl`）；
3. 停掉 inventory，等 `YichenServiceDown` 触发——scrape 15s 抓两次 + `for: 1m` + `group_wait: 10s`，
   大约 100 秒；
4. 核对接收端收到 firing，且 Alertmanager `/api/v2/alerts` 里也能看到；
5. 把 inventory 拉回来，等 resolved 自动解除（验证 `send_resolved: true`）；
6. 抽查落盘 JSON 的 labels 与 annotations。

换真实群机器人时改 `deploy/alertmanager/alertmanager.yml` 的 receiver。注意飞书/钉钉机器人的
报文结构和 Alertmanager 的 webhook 格式不同，直接把 URL 指过去会 400，中间需要一个适配层。

## 压测怎么跑

用 `ab`（macOS 自带）打网关，一次看限流与延迟：

```bash
# 1) 验证限流：auth 路由 10 QPS
printf '{"username":"demo","password":"admin123"}' > /tmp/login.json
ab -n 200 -c 10 -p /tmp/login.json -T application/json http://127.0.0.1:8088/api/auth/login

# 2) 看延迟：商品列表无限流
TOKEN=$(curl -s -X POST http://127.0.0.1:8088/api/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"demo","password":"admin123"}' | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['accessToken'])")
ab -n 1000 -c 20 -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8088/api/products
```

解读时注意两点：

- **限流是 fail-fast，不是排队**。`Requests per second` 显示的是客户端发出速率（实测 469/s），
  其中绝大多数是立刻被拒的 429，真正放行的就是 10 QPS。看 `Non-2xx responses` 才准；
- 指标要等 Prometheus 下一次抓取（15s）才看得到，压完立刻查 `status="429"` 会是空的。
  另外被限流的请求 `uri` 标签是 `UNKNOWN`——拒绝发生在路由匹配之前，指标里区分不出是哪个路由。

## 并发超卖怎么验

限流压测看的是"被挡掉多少"，这里看的是"抢到的人是否正好等于库存"。
脚本用 `threading.Barrier` 让 20 个线程同一时刻发请求，每个请求带独立的 `X-Idempotency-Key`：

```bash
# 1) 把库存改成 5 并清缓存（缓存 key 是 yichen:inventory:<productId>，不是 yichen-cloud 前缀）
docker compose -f deploy/docker-compose.yml exec -T mysql \
  mysql -uroot -pyichen123456 -e "update yichen_inventory.t_inventory set available=5 where product_id=1001"
docker compose -f deploy/docker-compose.yml exec -T redis redis-cli DEL yichen:inventory:1001

# 2) 20 并发抢 5 件
python3 scripts/stress-order.py --stock 5 --concurrency 20
```

通过的标准不是"没报错"，而是三条同时成立：

- 成功数**正好等于**库存数（5 件库存必须恰好 5 单成功，多一单就是超卖，少一单是少卖）；
- 失败的业务码**全是 3001**（库存不足）。出现 503 说明下游异常被降级了，出现 409/其他说明冲突没收敛；
- 压测后库存 = 0，且 `t_inventory_log` 的 DEDUCT 条数 = 成功单数。

脚本会自己判读并在任何一条不满足时返回非 0，可以直接挂到 CI 的集成测试阶段。

### 踩过的坑

- **改了库存不删缓存等于没改**：读接口先查 `yichen:inventory:<id>`，5 分钟 TTL。忘记删会看到改前的值；
- **压测会留下待支付订单**：15 分钟后 `OrderTimeoutCloseJob` 会把它们关掉并回补库存，
  所以"压测后库存"这个基线只能保持 15 分钟，下一次压测前必须重新对齐；
- 别用 `update ... set available=5, version=version+1` 之外的方式改库存——`version` 是乐观锁依据，
  不 +1 会让并发的 `updateById` 全部失配。

## 幂等怎么验

```bash
python3 scripts/verify-idempotency.py
```

下单必须满足四条，脚本逐条断言：

1. **失败不占锁**：先发一个必然失败的请求（两行同商品各 600 件，合并后超限），
   再用**同一个 key** 发正常请求，必须 200。这条最容易漏——先加锁、后校验入参，
   校验抛异常就没有代码释放锁，key 被占到 TTL（10 分钟）结束；
2. 同 key 连发两次：第二次 409/4003，库存只减 1；
3. 同 key 20 并发：只成功 1 单、其余 4003、库存只减 1；
4. 不同 key 20 并发：全部成功，互不影响。

### 为什么第 1 条重要

正常路径（每次都成功）永远看不出加锁顺序的问题。只有当"第一次失败、第二次用同一个 key"
时才会暴露，而客户端在超时重试、用户连点提交时正好是这个模式。修复前实测：
同 key 重试返回 409「订单重复提交」，和真实原因（参数错）毫无关系，用户无从下手。

对应的单测是 `should_not_take_idempotent_lock_when_item_validation_fails`，
它断言的是 `markIfAbsent` 从未被调用，比断言"抛了异常"更靠得住。

## 支付与关单竞态怎么验

```bash
python3 scripts/verify-pay-close-race.py            # 两个场景，约 5 分钟
python3 scripts/verify-pay-close-race.py --skip-b   # 只验迟到支付，约 3 分钟
```

订单超时边缘时关单任务和支付回调会同时改状态，出错的后果是钱货两空。
脚本从两个方向验：

**A 关单先到**：下单 → 改 `create_time` 到 16 分钟前 → 等真正的关单任务关掉它 →
再发支付回调。断言订单仍是 CANCELLED、自动建了退款单、库存不再变动。

**B 支付先到**：多单同时处于超时窗口、支付回调并发打入。断言终态只有 PAID/CANCELLED，
且 `最终库存 == 基线 - 下单数 + 被关单数`。等式偏大是"付了钱还回补了库存"，
偏小是"关了单没回补"，两种都是缺陷。

### 两个注意点

- 基线库存一定要在**下单之前**读。先下单再读会把已扣的量算进基线，等式永远差一个下单数，
  看起来像业务 bug，其实是用例写错。
- B 里支付通常总是先到（回调即时、关单 60 秒一轮），验到的是"已支付的单不会被误杀"，
  不是毫秒级交错。后者由 `UPDATE ... WHERE status='PENDING_PAYMENT'` 的单语句原子性保证，
  不需要压。

改关单任务、`markPaid`/`markCancelled` 的条件、或退款自动建单逻辑后必须重跑。

## 多商品交叉下单怎么验

```bash
python3 scripts/stress-multi-item.py                    # 5 轮 × 20 并发
python3 scripts/stress-multi-item.py --concurrency 30
```

两个商品、顺序相反、同时进场：奇数号买 [A,B]，偶数号买 [B,A]。
单商品压测永远压不出交叉等待，这类死锁只有反向顺序才会出现。

断言三项：每单都 200（出现 503/500 基本就是死锁被抛出来了）、两个商品库存各减少
成功单数、库存服务日志没有 Deadlock。

### 这套用例做过负控

把 `InventoryService.normalize()` 的 `TreeMap` 换成 `LinkedHashMap`（保持入参顺序、
不排序）后重建，同参数跑 30 并发：**118 单失败、日志 65 次 Deadlock**，
而且失败足够多之后熔断器打开，后续几轮直接 0 成功。恢复排序后 150 单全绿。

所以这个脚本确实是有效的，不是空转。改动库存侧加锁逻辑后必须重跑。

## Kafka 挂掉怎么验

```bash
python3 scripts/verify-mq-down.py            # 停 Kafka → 下 5 单 → 恢复
```

消息中间件不该成为下单的硬依赖，四件事都要成立：

1. 停服期间下单仍然 200；
2. 库存按成功单数准确扣减；
3. 日志里出现「事件发送失败」——这条是反向证据，没有它说明 Kafka 根本没停成，用例在空转；
4. 恢复后 **offset 必须增长**。只断言"不报错"不够，事件被静默吞掉时同样不报错。

### 数日志要轮询，不要查一次就下结论

`send()` 是异步的：下单时它只是把消息放进累加器，真正的失败回调要等
`delivery.timeout.ms`（这里配的是 5 秒）之后才会打日志。

所以「停 Kafka → 下单 → 数日志」这条链路里，第三个数日志的动作必须等。
机器越快越容易踩：本地 5 单要 8 秒，日志早就有了；CI 上 5 单 3 秒跑完，
那一刻日志还一条都没有，脚本会误判成"异常被吞"。

正确写法是轮询到出现为止（带一个上限），不要 `sleep 固定秒数` 也不要查一次就断言。

## MQ 没起来时服务还能不能启动

上面验的是「Kafka 运行中被停掉」。还有一条更狠的分支：**Kafka 容器根本不存在时重启业务服务**。

这是消费者特有的问题。`@KafkaListener` 的容器在上下文 refresh 阶段启动，consumer 构造时就要解析
`bootstrap.servers`；主机名解析不了直接抛 `ConfigException`，应用以退出码 1 退出。
只有 producer 的服务不受影响（懒加载），所以不能拿 payment 的表现推断 order。

验法（关键是不让 compose 帮忙拉依赖）：

```bash
cd deploy
MYSQL_PORT=3307 docker compose stop kafka
MYSQL_PORT=3307 docker compose stop order-service
MYSQL_PORT=3307 docker compose up -d --no-deps order-service   # --no-deps：不自动拉起 kafka
docker inspect --format '{{.State.Health.Status}}' yichen-cloud-order-service-1
```

要求：容器最终 `healthy`（本项目 50 秒），日志里是 `Kafka 消费者启动失败...10 秒后重试`，
而不是 `Exited (1)`。

恢复验证：

```bash
MYSQL_PORT=3307 docker compose start kafka
docker logs yichen-cloud-order-service-1 2>&1 | grep "定时重试 容器数"   # 10 秒内应出现
```

然后下一单、打支付回调，订单应在 1 秒内变 `PAID`——这一步不能省，`已启动` 的日志不代表真能消费。

### 三个会让你误判的坑

**一、`start()` 不抛异常不等于启动了。** 实测过 broker 不可解析时 `container.start()` 静默返回，
容器并未进入运行态。只看异常会判成成功、关掉重试线程，消费者永久失联。必须再查 `isRunning()`。

**二、`docker compose stop` 不删容器，日志会累积。** 再次 `up` 复用同一个容器，`docker logs`
里会同时出现上一次运行的输出，看起来像"同一进程里成功了又失败"。判断是不是同一次运行，
先看 `docker inspect --format '{{.Created}} {{.State.StartedAt}}'`。

**三、接上之后还有约 45 秒空窗。** 新 consumer 要等旧成员的 `session.timeout.ms`（默认 45 秒）
过期才能完成 rebalance。日志表现是 `(Re-)joining group` 与 `Successfully joined` 相隔 40 多秒。
这期间的事件不丢（offset 还在），只是延迟消费；别把这段延迟当成"消费者没起来"。

### 为什么耗时会有两种表现

`send()` 只在元数据不可用时才阻塞：

- producer 还缓存着元数据 → 直接进累加器，下单 0.10 秒；
- 服务重启过 / 元数据过期 → 真的等，耗时 ≈ `max.block.ms`。

所以"Kafka 挂了但下单变慢"通常只在后者出现。当前 `max.block.ms: 500`，
最坏约 0.6 秒。这个值不能随手调大：它是同步占 Tomcat 线程的，Kafka 长时间不可用时
线程池可能被占满，连不依赖 Kafka 的接口也会受影响。

### 注意

- compose 里 kafka **没有 healthcheck**（`depends_on` 用的是 `service_started`），
  不要用 `docker inspect` 判断就绪，以能否读到 topic offset 为准；
- `ORDER_CREATED` 目前没有消费者，这个事件丢失不影响业务；
  `PAYMENT_SUCCEEDED` 有消费者，丢了会让订单停在待支付，靠 `PaymentReconcileJob` 兜底。

## CI 里怎么验

CI 是两个 job，`integration` 依赖 `verify`，前者红了后者不会跑。
本地跑全套等价于这两个脚本连跑：

```bash
mvn -B -ntp verify                                     # 格式 + 静态检查 + 128 单测
python3 scripts/smoke.py                               # 26 项接口冒烟
python3 scripts/stress-order.py --stock 5 --concurrency 20
python3 scripts/verify-degrade.py
```

CI 上不起 prometheus / alertmanager / grafana / zipkin，所以 `verify-alert.sh`
不在 CI 里跑，告警链路仍靠本机验证。改告警规则时别忘了本地补一次。

端口差异要注意：本机栈用 `MYSQL_PORT=3307`（3306 被别的项目占），CI 用默认 3306。
workflow 里用 job 级 `MYSQL_PORT` 显式声明，脚本读同一个变量，两边才不会错位。

失败时 CI 会把所有容器日志打成 `container-logs` artifact，先看
`yichen-cloud-order-service-1.log` 里的异常栈，再看 `ps.txt` 确认哪个容器没起来。

## 下游挂掉怎么验

前面所有用例验的都是"正常返回"和"业务失败"（库存不足）。真正该问的是：
**下游服务彻底挂掉时，用户看到什么、库存会不会被误扣、恢复后要不要人工干预。**

```bash
python3 scripts/verify-degrade.py            # 停库存服务 → 打 18 次 → 拉起服务
```

它按顺序断言四件事：

1. 停服期间每次响应都是 503 + 「库存服务暂不可用」。出现 500 说明异常没被翻译，
   出现 200 说明假成功，出现超时说明建连配置有问题；
2. 库存数字一件都没变。下游不可用时宁可卖不出去，也绝不能少卖或超卖；
3. 日志里出现 `CircuitBreaker ... is OPEN`。**判据只看日志，不看耗时**——
   容器停掉后连接本来就被拒绝，即使熔断没生效也很快，拿耗时当证据会自欺欺人；
4. 服务拉起来后能自动恢复 200，不需要重启 order-service。

脚本在 finally 里无条件把库存服务拉起来，中途失败也不会把环境留在停服状态。

### 停服后的耗时曲线怎么读

停服后每 2 秒打一次，能看到两个阶段：

```
第 0–18 秒   约 600ms   实例还在注册表里，每次真实建连，等 connect-timeout
第 20 秒起   约 50ms    熔断累积够失败次数后打开，直接拒绝
```

所以 `connect-timeout` 不要设成秒级：同机容器 RTT 是微秒级，2000ms 意味着
死实例上每个请求白等 2 秒。当前 order/auth 是 500ms、网关 1000ms。
改这个值之后要重跑本脚本，看 p50 是否下降。

`minimum-number-of-calls: 10` 决定了要失败多少笔才熔断，也就是"最多有多少个用户
要为一次宕机各付一次建连超时"。调小打开更快，但更容易被偶发抖动误触发。

## 冷启动首单怎么验

`KafkaTemplate` 是懒初始化的，producer 在第一笔业务消息时才建连接、拉元数据。
而 `max.block.ms` 只有 500ms（为了 Kafka 挂掉时别拖慢主流程），首次拉元数据经常超过它——
于是**服务重启后的第一笔支付，成功事件必然发失败**。表现是回调 200、订单停在 `PENDING_PAYMENT`，
2 分钟后被对账补上，看起来"偶尔慢一点"，很容易放过。

复现只要三步，不需要停 Kafka：

```bash
cd deploy
MYSQL_PORT=3307 docker compose restart payment-service
# 等它 healthy，然后立刻下单 + 打支付回调
```

判断标准不是接口返回码（永远是 200），而是两件事：

1. 订单多久变 `PAID`
2. `docker logs yichen-cloud-payment-service-1 | grep 支付成功事件发送失败` 有几条

修复前每次重启稳定出现 1 条，修复后 0 条、订单 1 秒内 `PAID`。

### 预热失败不等于启动失败

`DomainEventPublisher.warmUp()` 在 `ApplicationRunner` 里跑，Kafka 起不来时会 warn 两条
（每个 topic 一条），然后照常启动。验法：停 Kafka → 重启 payment → 看它是 healthy 而不是 Exited，
并且登录接口仍然 200。预热本身最长会拖 `2 × 3 × 500ms`，不要把这个时长当成启动变慢。

## 事件丢了谁来补

`PaymentReconcileJob`（`yichen.reconcile.payment.interval: 60s`、`initial-delay: 30s`）
扫 2 分钟前还是 `PENDING_PAYMENT` 的订单，用 HTTP 直连 payment 查状态，PAID 就补成 `PAID`。

验法（**全程不要重启 Kafka**，否则证明不了它不依赖 MQ）：

1. 下单，记下订单号
2. `docker compose stop kafka`
3. 打支付回调 → 200，3 秒后订单仍是 `PENDING_PAYMENT`（确认事件真的丢了）
4. 盯订单状态，不做任何操作

实测 145 秒后变 `PAID`。这个数由「订单创建 2 分钟」+「job 60 秒一轮」决定，
最坏约 3 分钟，远早于 15 分钟的超时关单，所以不会出现"付了钱又被关单"的情况。

### 积压成片时怎么量吞吐

单笔验证只证明"能补"，不证明"补得动"。要对账追上业务，得造一批积压看它几轮清完。

造积压：停 Kafka → 并发下单并逐单打支付回调（事件全丢，订单全停在 `PENDING_PAYMENT`）→
用 `create_time > now() - interval N minute` 统计状态分布，每 20 秒采一次点。

读曲线时注意三件事：

**一、第一轮补不满是正常的，不是缺陷。** `MIN_AGE_MINUTES=2` 按创建时间过滤，而积压订单是
跨若干秒陆续创建的，门槛会先放过最早那一截。120 单跨 11 秒创建，首轮只放过前 2 秒的 20 单。
怀疑时钟偏差时同时打 `min/max(create_time)` 和各容器的 `date`——本项目两边是一致的。

**二、真正要看的指标是「单轮耗时 ÷ 轮次间隔」。** 120 单的实测是单轮处理 50 单 0.3~0.7 秒、
间隔 60 秒，也就是周期里 59 秒空闲，吞吐却被批次大小锁在 50 单/分钟。这个比值远小于 1
就说明瓶颈在批量配置，不在处理能力。

**三、对账的补齐速度要和下单速度比。** 实测下单是 567 单/分钟，对账原设计 50 单/分钟，
差 11 倍——Kafka 挂 5 分钟积压 2800 单，要补 56 分钟，而关单线是 15 分钟。只验"能补"永远
发现不了这个问题。

改造成单次执行内连续补多批后的对照：

| | 改造前 | 改造后 |
|---|---|---|
| 120 单补齐 | 3 轮 / 4 分钟（20 → 50 → 50） | 1 轮 / 1.32 秒 |
| 吞吐上限 | 50 单/分钟 | 500 单/轮 |

日志里看 `对账补偿完成 扫描=N 补齐=M` 的汇总行，配合首末两条补偿日志的时间戳算单轮耗时；
超预算时会有 `对账补偿超出单次时间预算` 的 warn，说明积压比单轮能处理的还多。

## 容器化怎么验

本机进程跑通不等于容器跑通：容器里的 `localhost` 不是宿主机，端口映射和容器内端口也不是一回事。
换方式之后这套至少要跑一遍。

```bash
# 1. 编译（镜像只装 jar）
mvn -DskipTests package

# 2. 构建并启动 7 个业务服务
cd deploy
MYSQL_PORT=3307 docker compose up -d --build

# 3. 等业务服务健康（首次约 75 秒）
MYSQL_PORT=3307 docker compose ps --format '{{.Service}}\t{{.State}}\t{{.Health}}'

# 4. 接口级回归
python3 scripts/smoke.py
```

判断标准：7 个业务容器全部 `healthy`，`smoke.py` 26/26。

### 容器内地址与宿主地址

| 谁访问 | MySQL | Kafka | Nacos |
| --- | --- | --- | --- |
| 容器里的服务 | `mysql:3306` | `kafka:9092` | `nacos:8848` |
| 宿主机上的工具 | `127.0.0.1:3307` | `127.0.0.1:29092` | `127.0.0.1:8848` |

这些值通过 compose 的 `x-java-env` 注入，`application.yml` 里的 `${MYSQL_HOST:127.0.0.1}`
这类占位符保持原样，所以两种运行方式共用同一份配置，不需要改代码或改 yml。

### 定时任务要单独确认

`OrderTimeoutCloseJob` 在没有超时订单时直接 `return`，日志里什么都不会留——「没报错」
不等于「在跑」。想验证就临时把阈值压到 0：

```bash
# 在 order-service 的 environment 里加
YICHEN_ORDER_TIMEOUT_MINUTES: "0"
# 重建后下一个不支付的订单，等 60~90 秒
docker compose up -d --force-recreate order-service
```

订单应从 `PENDING_PAYMENT` 变 `CANCELLED`，库存先减后加回到原值。验完把这一行删掉再重建，
否则所有待支付订单都会在下一轮被关掉。

### 切回本机进程

```bash
cd deploy
MYSQL_PORT=3307 docker compose stop gateway auth user-service product-service \
  inventory-service order-service payment-service
```

同时把 `deploy/prometheus/prometheus.yml` 的抓取目标从服务名改回
`host.docker.internal:<端口>`，否则 Prometheus 七个 target 全部 `down`。

## 接口文档怎么验

文档不是「能打开就算」——接口变了文档没变、Try it out 打不通，比没有文档更误导。每次改接口至少过一遍：

```bash
# 1. 六个服务的文档都能通过网关取到，且路径数符合预期
for s in auth user product inventory order payment; do
  printf "%s " $s
  curl -s "http://127.0.0.1:8088/docs/$s/v3/api-docs" \
    | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d["info"]["title"], len(d["paths"]))'
done

# 2. 内部接口不该出现
curl -s http://127.0.0.1:8088/docs/inventory/v3/api-docs | grep -c internal   # 期望 0

# 3. servers 指向网关，不是 172.x 内网 IP
curl -s http://127.0.0.1:8088/docs/order/v3/api-docs | python3 -c \
  'import sys,json; print(json.load(sys.stdin)["servers"][0]["url"])'            # 期望 http://127.0.0.1:8088/api
```

当前基线：auth 4、user 3、product 3、inventory 1、order 3、payment 3，共 17 个对外接口。

`servers` 那条最容易漏：本机进程跑时 springdoc 会填 `http://127.0.0.1:8204`，看着没问题；
一进容器就变成 `http://172.21.0.15:8204`，Swagger UI 的 Try it out 全部超时——所以统一在
`OpenApiConfiguration` 里写死网关地址，不依赖运行时 IP。

## 群机器人怎么接

Alertmanager 的 webhook 格式和飞书/钉钉机器人不兼容，中间必须有一层适配：
`scripts/alert-forward.py` 收 Alertmanager 的 JSON，翻成机器人要的结构再转发。

```bash
# 1. 飞书：把机器人的 webhook 地址给它（开了签名校验就再加 --feishu-secret）
ALERT_FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/xxx \
    scripts/alert-forward.py

# 2. 钉钉（机器人开了「加签」才需要 SECRET；不加签的只填 WEBHOOK）
ALERT_DINGTALK_WEBHOOK=https://oapi.dingtalk.com/robot/send?access_token=xxx \
ALERT_DINGTALK_SECRET=SEC开头的密钥 \
    scripts/alert-forward.py

# 3. 只核对格式、不真的发到群里
scripts/alert-forward.py --dry-run --verbose
```

然后把 `deploy/alertmanager/alertmanager.yml` 里 `route.receiver` 改成 `group-bot`。

### 不接真实机器人也能验的部分

适配层的行为可以完全用本地假端点验证，不需要机器人地址：

```bash
# 假飞书：起一个只落盘并回 {"code":0} 的服务
# 然后让适配器指向它，手工 POST 一个 Alertmanager 结构的 payload
curl -X POST http://127.0.0.1:9100/alert -H 'Content-Type: application/json' -d '{
  "status":"firing",
  "alerts":[{"status":"firing",
             "labels":{"alertname":"YichenServiceDown","instance":"inventory:8203"},
             "annotations":{"summary":"服务不可达"}}]}'
```

验证过这几点：语义（firing 用 🔴、resolved 用 🟢）、字段缺失时不打印 `None`、
飞书 text 消息里不能出现 markdown 的 `**`（会原样显示成星号，已按渠道区分）、
投递失败返回 **502** 让 Alertmanager 重试而不是静默丢消息。

真实群里收到什么，只能有了 webhook 才能确认——这一步没有绕过办法。

## 事件流能不能当账看

不能。这条结论是量出来的，不是推的。

`yichen-order-created` 从建起来就没有消费者，直到接了商品销量统计才第一次有人读它。
接入时发现库里有 938 单，topic 里只有 39 条事件：

```bash
docker compose -f deploy/docker-compose.yml exec -T mysql \
    mysql -uroot -pyichen123456 -N -e "select count(*) from yichen_order.t_order"

docker compose -f deploy/docker-compose.yml exec -T kafka \
    /opt/kafka/bin/kafka-get-offsets.sh --bootstrap-server localhost:9092 \
    --topic yichen-order-created --time -1
```

差的那些全是在 Kafka 停着的时候下的单。系统刻意允许这样：Kafka 不可用时下单要成功，
代价是那段时间的事件永久丢失。所以任何"从事件流重算"的东西——销量、榜单、报表——
都只能是趋势，对不上账是设计的一部分，不是缺陷。

要用事件流做账，得先有 outbox（业务写库和事件同事务落盘，再由后台补发）。
那是另一个量级的改造，目前没做。

### 怎么验销量累加本身是对的

```bash
python3 scripts/verify-sales.py
```

脚本做两件事：

1. 下 `1001 x2 + 1002 x1`，断言两个商品的 `sales_count` 分别 +2、+1（按件数，不是按下单次数）；
2. 把刚下这单的事件从 topic 原样读出来、重新写回去，断言销量一动不动。

第 2 条是关键。Kafka 是至少一次投递，rebalance 也会让同一条消息被处理两次，
销量一旦多加没有回滚路径。

手工验的时候容易看错的地方：

```bash
# 要看数据库，别看接口
docker compose -f deploy/docker-compose.yml exec -T mysql \
    mysql -uroot -pyichen123456 -N -e "select id, sales_count from yichen_product.t_product"
```

商品详情有 10 分钟缓存，而消费者**故意不清缓存**（清的话热商品一有人下单就把缓存打穿）。
所以接口返回的销量会滞后，DB 才是当前值：

```bash
# 要立刻看到最新销量，先删缓存
docker compose -f deploy/docker-compose.yml exec -T redis redis-cli DEL yichen:product:1001
```

### 并发下单会不会丢更新

不会，因为累加是数据库侧原子自增（`sales_count = sales_count + ?`），不是读出来加完再写回。
实测 10 并发对同一商品各下 1 单，10 单全成功，销量正好 +10。

这条要是写成"先 select 再 update"，20 并发下大概率少加几件，而且日志里什么都看不出来。

### 重启和 Kafka 停机

product 也配了 `listener.auto-startup: false`，消费者交给 `KafkaConsumerStarter` 在就绪后启动。
两个场景都验过：

- Kafka 停着 `docker compose restart product-service` → 24 秒 healthy，不会 Exited；
- `docker compose start kafka` → 10 秒内消费者接上。

注意重启后 offset 是从 Kafka 提交位点续的，不会重放历史消息，销量不会重复累加。
如果哪天看到重启后销量翻倍，先查消费组的 `CURRENT-OFFSET` 是不是被重置成 0 了。

## 限流到底有没有生效

写死的规则最容易骗人：`GatewayRateLimitConfiguration` 里配了三条，看起来完整，
但只要路由 id 对不上，就等于没配——而且现场表现是"请求全部通过"，
比限流生效时更平静。

```bash
python3 scripts/verify-ratelimit.py
```

本地实测的分布（每次略有浮动，看量级）：

```
auth 路由 25 并发  → 10 个放行、15 个 429
order 路由 70 并发 → 50 个 200、20 个 429
```

要断言的是"确实拦住了"，不是"恰好拦了 N 个"。共享 CI runner 上请求可能跨秒完成，
跨一秒就多放行一整桶，做精确断言必然 flaky。

### 手工验的时候注意两件事

**一、限流按秒的令牌桶，验完要等窗口恢复。** 打完 auth 那波立刻登录，大概率拿到 429。
等 2 秒再试；如果还是 429，说明规则不是 10 QPS 而是更低，或者压根没恢复（后者才是故障）。

**二、429 的响应体要认。** 正确形态是网关统一错误体：

```json
{"code":429,"message":"触发网关限流，请稍后重试","data":null}
```

如果看到的是 Sentinel 默认的 `Blocked by Sentinel (flow limiting)` 纯文本，说明
`spring.cloud.sentinel.scg.fallback` 那段配置没生效，前端按 JSON 解析会直接崩。

### 限流对正常业务的影响

下单实测能力 567 单/分钟 ≈ 9.5 QPS，order 路由阈值 50，有 5 倍余量，不会误伤。

真正的紧的是 auth 的 10 QPS，而且 login / refresh / logout 共用这一个桶。判断要不要放宽，
别看"够不够用"，看这两条：

- 峰值同时登录人数是否接近 10（比如早上 9:00 整点打卡式登录）；
- 前端在多个标签页 token 同时过期时，会不会各自发一次 refresh。

任一条成立，正确做法是把 refresh 拆成独立路由单独定阈值（比如 30），
而不是把 auth 整体调大——整体调大等于把防爆破边界一起放开。

## 配置改了，不重启能生效吗

能，但只有明确写成"每轮现读"的地方能。默认情况下**不能**，而且日志会骗你。

判断一个配置能不能热刷，看它怎么被读取：

| 读法 | 改 Nacos 后 |
|---|---|
| `@Value` 注入构造器参数、赋给 `final` 字段 | 不生效，要重启 |
| `@ConfigurationProperties` 且 bean 没 `@RefreshScope` | 不生效，要重启 |
| 每次执行时 `environment.getProperty(...)` | **立即生效** |
| `@Scheduled` 的 `initial-delay` / `interval` | 永远不生效（启动时解析一次） |

### 现象：日志说成功了

```bash
# 发布一条配置（注意 tenant=public，不带的话读的是空 namespace）
curl -X POST http://127.0.0.1:8848/nacos/v1/cs/configs \
  --data-urlencode "dataId=yichen-order-service.yaml" \
  --data-urlencode "group=YICHEN" \
  --data-urlencode "tenant=public" \
  --data-urlencode "type=yaml" \
  --data-urlencode "content=yichen:
  order:
    timeout-minutes: 1
"

# 回读（同样要带 tenant=public）
curl -s "http://127.0.0.1:8848/nacos/v1/cs/configs?dataId=yichen-order-service.yaml&group=YICHEN&tenant=public"
```

服务日志会立刻打印：

```
[Nacos Config] Receive Nacos config change: dataId=yichen-order-service.yaml, group=YICHEN
Refresh keys changed: [yichen.order.timeout-minutes]
```

**这两行只说明 Environment 更新了，不说明业务代码用上了。** 这是最容易误判的地方。

### 怎么验"真的生效了"

```bash
python3 scripts/verify-config-refresh.py
```

脚本做的是：发布 1 分钟阈值 → 造单并把 `create_time` 挪到 3 分钟前 → 等关单任务 →
断言订单变 `CANCELLED` → **断言 order 容器 `StartedAt` 没变** → 恢复配置。

最后那条断言不能省。没有它，"重启后读到新值"也能让脚本通过，测的就不是热刷新了。

手工验的时候，反向也要做一次：改回 15 分钟，再造一单挪到 3 分钟前，订单应该**不动**。
只做正向的话，"配置只生效一次"这类问题会漏掉。

### 为什么阈值配 0 不会把所有单关掉

`OrderTimeoutCloseJob.resolveTimeoutMinutes()` 对 `<= 0` 的配置直接回退到 15 分钟并打 warn：

```
超时关单阈值配置异常，回退到默认值 15 分钟 actual=0
```

因为 0 会让所有待支付订单在下一轮被立刻关掉，等于把支付入口关了。这种配置错误应该在
日志里喊出来，而不是默默执行。

### Nacos 3.1.1 的两个坑

- v1 的 `GET /nacos/v1/cs/configs` **必须带 `tenant=public`**。不带的话读的是空 namespace，
  一直返回 `config data not exist`——而同一时刻 POST 是成功的，非常容易误判成"写失败"。
- v2 / v3 的配置 API 返回 410，提示改用 `/v3/admin/cs/config`。要抓接口优先用 v1。

## 事件为什么会被"发不出去"

系统里所有 Kafka 消息都是异步发的，发失败只记一条 error，不影响主流程。这是刻意选的：
Kafka 挂了要能下单、能支付。代价是**事件会真的丢**，只能靠对账补。

丢的原因不止一种，需要分清：

| 原因 | 现象 | 处理 |
|---|---|---|
| Broker 整个不可用 | `事件发送失败 ... TimeoutException` | 对账兜底，2 分钟后订单自己变 PAID |
| **producer 是冷的** | 同样是 TimeoutException，但只在服务刚重启后的第一笔 | 预热；这是本节的重点 |
| 消费端处理失败超过重试 | 消息进 `*.DLT` | `scripts/replay-dlt.sh` 重放 |

### "冷的 producer"是什么

`KafkaTemplate` 懒初始化：第一笔 `send()` 才去建连接、拉元数据。而 `max.block.ms` 配的是 500ms
（为了让 Kafka 挂掉时不拖慢下单），首次拉元数据经常超过这个时间——所以**服务重启后的第一笔**
必然失败，第二笔就正常了。

预热就是把这个开销挪到启动期。但预热本身有两种写法，差别很大：

```java
// 错：试 3 次就放弃。服务比 Kafka 先起来时必全失败，恢复后也没人再试
for (int i = 0; i < 3; i++) { try { partitionsFor(topic); return; } catch (...) { sleep(500); } }

// 对：后台线程退避重试到成功，Kafka 什么时候好、producer 什么时候变热
new Thread(this::warmUpUntilReady).start();
```

现在的实现是后者，退避 500ms → 1s → 2s → 4s → 封顶 10s。

### 怎么验

```bash
python3 scripts/verify-warmup.py
```

脚本会：停 Kafka → 重建 payment → 断言服务照样起来（如果预热写成了同步阻塞，这里可能直接起不来）
→ 起 Kafka → 等后台预热自动恢复 → 支付一笔 → 断言 `yichen-payment-succeeded` 的 offset 正好 +1。

**为什么断言 offset 而不是订单状态**：Kafka 恢复后消费者那边还有一段 rebalance 空窗
（实测约 44 秒，等旧成员 `session.timeout.ms` 过期）。等订单变 PAID 会把"事件丢了"和
"消费慢了"混在一起，失败了分不清是哪个问题。

手工看的话，认这两行日志：

```
WARN  Kafka 生产者预热失败，转为后台退避重试（不影响启动，也不影响下单）
INFO  Kafka 生产者预热成功 耗时=46252ms 尝试=9次（期间 Kafka 曾不可用）
```

第二行的「期间 Kafka 曾不可用」说明这是恢复后才热起来的，不是启动时一次成功。

### 这个修复没解决什么

预热成功之前发出的消息**仍然会丢**。退避封顶 10 秒，所以最坏有 10 秒窗口。
要彻底关掉只能上 outbox：业务写库和事件同事务落盘，再由后台补发，事件丢失率才能真正归零。

现在的说法是"窗口从无限缩到 10 秒"，不是"不丢了"。

## 回归测试该做多大范围

改动落地之后要不要全量回归，不按"改了几行"判断，按"谁依赖它"判断。

### 按改动位置定范围

| 改了什么 | 至少要跑 |
| --- | --- |
| `yichen-common/*`、`yichen-api` | 全量（155 个单测 + 全部脚本），所有服务都依赖 |
| 单个 service 的业务代码 | 该模块单测 + 该服务相关的脚本 |
| `deploy/sql/*` | 必须实跑建库，`mvn verify` 查不出 DDL 写错 |
| `application.yml` / Nacos 配置 | 必须实跑，而且要验"热刷新后真的生效"（见上文那节） |
| 只动文档、脚本 | 跑受影响的那个脚本即可 |

### 四样东西碰了就必须实跑

单测能覆盖逻辑，覆盖不了运行时行为。碰到这四类，光有单测不算验证过：

1. **消息消费** —— 消费者起不来、offset 提交错、幂等键漏了，单测全绿，运行时是静默的；
2. **定时任务** —— cron 表达式、`initial-delay` 解析、多实例重复执行，只有真跑才看得见；
3. **跨服务调用** —— 熔断、降级、超时、重试组合出来的行为，单测模拟不出来；
4. **数据库结构** —— 字段类型、默认值、索引，`mvn verify` 用的是 H2 或 mock，跟 MySQL 不是一回事。

### 为什么 CI 里那 15 个脚本不能省

限流失效、幂等失效、消费丢事件——这几类问题**都没有症状**。请求全 200，
监控曲线比正常时还好看，只有真跑并发、真停一次中间件才暴露。所以它们必须挂在 CI 上，
而不是留在某个人电脑里的一次性脚本。

### CI 耗时怎么优化

优化之前先量。`/actions/runs/<id>/jobs` 的 `steps[].started_at` 能拿到每一步的耗时，
先分清两笔账：

- **固定成本**：打包、构建镜像、起栈、等健康，一条都跳不掉；
- **脚本自身**：可以优化。

实测 636 秒里固定成本 164 秒（26%），剩下的主要被两个脚本吃掉。先把脚本里的饥饿等待找出来：

```python
# 反面例子
time.sleep(130)  # 等关单任务跑一轮

# 改法：终态单调，轮询到就返回
deadline = time.time() + 130
while True:
    if all(终态(o) for o in orders):
        break
    if time.time() >= deadline:
        break
    time.sleep(3)
```

**能这样改的前提是"等的那个值只会单向变化"**。订单终态（PAID / CANCELLED）不会再变回去，
所以轮询安全；如果等的是"某段时间内不能再出现某状态"，就必须老实等满。

还有一种等待是**重复等待**：`verify-degrade.py` 先等库存容器 healthy（十几秒），
再 `sleep(12)` 等熔断器冷却 10 秒。但容器恢复的这段时间熔断器已经在冷却了，第二段纯属叠加。
识别方法很简单——**问一句"我在等的这件事，是不是上面某一步已经顺便等掉了"**。

反过来，有的慢不能改。`verify-config-refresh.py` 的 110 秒里大半是真的在等一个 60 秒的
调度周期，压掉它等于把断言变弱——**慢分两种，一种是浪费，一种是成本**。

### 什么能拿来当轮询条件

只有**结构化、单调**的状态才可以：

| 可以 | 不可以 |
| --- | --- |
| 订单终态（PAID / CANCELLED） | 日志里出现某句中文 |
| 容器 health 状态 | "看起来应该好了"的耗时 |
| Kafka topic offset | 某个缓存的剩余 TTL |

日志文案是脚本和代码之间的隐式契约，改文案（哪怕只是加个词）就会让轮询永远等不到、
或者错误匹配到上一轮运行残留的日志。这类耦合省下的十秒钟，不值得换一个"改了代码也不知道脚本已经失效"的隐患。

### 按路径分组（path filter）为什么不急着上

`dorny/paths-filter` 能让"只改 product 就只跑冒烟 + 销量"变成现实，但：

- 省不掉固定成本那 164 秒；
- 要维护"脚本 ↔ 模块"的映射表，映射漏一个就是**静默漏测**——这比多跑几分钟危险得多。

先用脚本提速把它压下来，等没有明显浪费了，再考虑分组。

## 死信队列怎么验证（以及为什么它一直在骗人）

### 一个"看起来在工作"的工具最危险

`replay-dlt.sh` 读不到消息时打印「没有待重放的消息」并 `exit 0`。
这个行为本身没错——DLT 空着说明没有失败消息。但它掩盖了两件事：

1. 企业里真有可能**从来没有死信**，因为消息根本没进 DLT，而是被默认错误处理器
   （重试 9 次后跳过）悄悄丢了；
2. `DeadLetterPublishingRecoverer` **默认后缀是 `-dlt`**，不是 `.DLT`。

两者的症状一模一样：脚本 PASS，什么都不发生。

所以这个工具必须配一个"制造失败"的验证脚本，光有工具不算数。

### verify-dlt.py 验的四件事

```
A. 投一条解析不了的消息          → 必须出现在 <topic>.DLT
B. 合法事件放进 DLT 再重放        → 订单必须变 PAID
C. 重放后 DLT 里的消息仍在        → 证明 Kafka 不会"消费即删"
D. product 的 ORDER_CREATED 也进 DLT → 证明错误处理器对两个服务都生效
```

B 段是关键。A 和 C 只证明"消息搬来搬去"，B 证明**一条真丢了钱的消息能救回来**。
只验 A 的话，replay 脚本即使把消息投到错误的 topic 也会 PASS。

### 为什么错误处理器要放公共模块

第三十三轮给 product 加了 `OrderCreatedListener`，但 `DefaultErrorHandler` 当时写在
order 自己的 `KafkaConsumerConfiguration` 里。product 用的是自动配置的容器工厂，
默认错误处理器重试 9 次后静默丢弃。

**配置写在某个服务里，新加的服务就一定会漏**。这类"每个消费者都需要"的东西
应该放在 `yichen-common-mq` 的 `MqAutoConfiguration` 里，用 `@ConditionalOnMissingBean`
留出覆盖空间。

### 写测试时踩的坑

- `DefaultErrorHandler.getBackOff()` 不是公开 API；
- recoverer 被包成 `BiFunction` 存在父类字段里，按类型反射也找不到。

结论：不要试图断言"错误处理器内部长什么样"，直接构造一条消息、调三次 `handleOne`、
断言 `kafkaTemplate.send` 收到的 topic。**验证行为，不验证结构**。

## 告警怎么测：拆成两段

告警链路是 `Prometheus 规则命中 → Alertmanager 分组 → webhook`。整条跑一次要 3～4 分钟
（scrape 15s + `for: 1m` + group_wait 10s），不可能挂在每次提交上。

拆成两段，各用各的办法：

| 段 | 怎么测 | 耗时 | 覆盖什么 |
| --- | --- | --- | --- |
| 规则表达式 | `promtool test rules` + 模拟序列 | 1 秒 | 指标名/label 拼错、阈值符号反了、for 时长 |
| 路由投递 | `POST /api/v2/alerts` + 本地 sink | 15 秒 | receiver 地址、路由匹配、webhook 可达 |
| 端到端 | `verify-alert.sh`（停服务真等） | 3～4 分钟 | 上面全部 + Prometheus 能抓到目标 |

前两段进 CI（`scripts/verify-alert-rules.sh`），第三段留本地。

### promtool 测试必须带反向断言

只写"满足条件要报警"是不够的——把 `> 0.85` 写成 `< 0.85`，正向用例照样通过。
所以每个规则都要补一段"全部正常值 → 不能报警"的 `exp_alerts: []`。

验证测试本身有没有效，最简单的办法是**故意改坏一条规则再跑**：

```bash
sed 's/> 0.05/> -1/' rules.yml > bad_rules.yml
promtool test rules bad_test.yml   # 必须 FAIL
```

如果改坏了还绿，说明测试是空的。

### Alertmanager 的两个行为要知道

1. **按 fingerprint 去重**：labels 完全相同的告警在 `repeat_interval`（1h）内只推一次。
   探针脚本复用固定 instance 时，第二次跑必然收不到，看着像"路由坏了"。
   用带时间戳的 instance 每次造新指纹。
2. **client 配置不校验可达性**：receiver 的 webhook 地址写错，Alertmanager 启动照样成功，
   只在投递失败时打日志。所以必须真推一条、真看接收端有没有收到。

### 探针脚本不要复用来源不明的进程

9099 上如果残留着上一次的接收端（写的是别的文件），脚本复用后去 grep 自己的新文件，
永远是空的，看起来像"没收到告警"。现在的做法是先问它 `GET /health`（接收端会回报
`out` 和 `pid`），写的地方不一致就报错退出，交给人决定要不要杀。

## 链路追踪怎么验（verify-trace.py，8 项，约 2 秒）

链路追踪的失效是静默的：上报失败只打一条 WARN，之后连 WARN 都没有；业务全 200，
响应头也照样带 traceId（那是网关自己生成的，跟有没有上报无关）。所以只能实跑。

```bash
python3 scripts/verify-trace.py            # 默认 http://127.0.0.1:9411
ZIPKIN_URL=http://zipkin:9411 python3 scripts/verify-trace.py
```

脚本先 `GET /api/v2/services` 确认 Zipkin 活着（并重试 15 秒等它起来），再登录下单，
从响应头取 `X-Trace-Id`，去 `/api/v2/trace/{id}` 取这条 trace 做六类断言：

1. 响应头有 `X-Trace-Id`；
2. Zipkin 里查得到这条 trace；
3. gateway / order / inventory / product / payment 五方都在；
4. 所有 span 的 traceId 与入口一致；
5. 三个下游各有对应路径的 SERVER span（`/internal/inventory/deduct`、`/internal/products/`、
   `/internal/payments`）；
6. order 侧至少有 3 个 Feign CLIENT span。

### 坑一：等待条件要写"服务到齐"，不是"trace 非空"

每个服务有独立的异步 reporter，span 分批到达。只判非空会在 gateway 那一批到达时就返回，
把正常的五服务 trace 判成断链——第一版就是这么错的，3/8 通过。

### 坑二：Boot 4 的 zipkin 属性名变了

`management.zipkin.tracing.endpoint` 是 Boot 3.4 的名字，Boot 4 绑的是
`management.tracing.export.zipkin.endpoint`。旧名在 metadata 里仍有条目，但没有废弃映射，
写了等于没写，endpoint 静默回落到 `http://localhost:9411`。

判断方法：`unzip -p spring-boot-zipkin-<ver>.jar META-INF/spring-configuration-metadata.json`，
看哪个属性 default 是真实的 URL、哪个是 None。或者直接反编译 `ZipkinProperties` 看
`@ConfigurationProperties` 的 value。

### 坑三：改了 pom 不加 clean，jar 不会重打

`maven-jar-plugin` 只比对 `target/classes` 时间戳，不检查依赖是否变化。加了依赖但源码没改，
模块 0.5 秒构建完、`BUILD SUCCESS`，jar 里却没有新依赖。

判断方法：`unzip -l target/*.jar | grep <新依赖>`，别只看构建是否成功。

### 负向验证

```bash
cd deploy && docker compose stop zipkin
TRACE_WAIT_SECONDS=5 python3 scripts/verify-trace.py   # 必须 FAIL，且只有一条「Zipkin 可达」
cd deploy && docker compose start zipkin
```

### 为什么这一轮没有加单测

正确性在跨进程传播上，进程内单测观测不到。硬写只能断言"某个类在 classpath 上"，
删掉依赖时它照样绿（前提是有人同时删了测试）。真正的守卫是上面这个脚本，已在 CI 冒烟之后执行。

## Grafana 看板怎么验（verify-grafana.py，11 项，约 35 秒）

```bash
python3 scripts/verify-grafana.py                       # 默认 http://127.0.0.1:3000 admin/admin
GRAFANA_URL=http://host:3000 GRAFANA_PASS=xxx python3 scripts/verify-grafana.py
```

验的不是"配置文件在不在"，而是"打开页面有没有数"：数据源真的注册了、看板真的加载了、
每条查询真能返回序列、在线实例数真的等于服务数、429 面板在真限流后真的会亮。

### 关键设计：用看板自己的 uid 去查

脚本从 `deploy/grafana/dashboards/yichen-overview.json` 读每个 panel 的 `datasource.uid`，
拿它去 `/api/datasources/proxy/uid/<uid>/...` 代理查询。**不硬编码 `prometheus`**——
uid 对不上正是空面板最常见的原因，硬编码会让脚本绕开这个故障、看着通过。

### 坑：`rate(...[1m])` 需要两个采样点

触发一轮 429 之后立刻查面板，永远是空。数据其实在 Prometheus 里（`status="429"` 有 14 条），
但一轮 burst 全部落在同一个 15 秒 scrape 间隔内，窗口里只有一个样本点，rate 算不出来。

做法：burst → 等 16 秒（跨过一个 scrape）→ 再 burst → 等 18 秒 → 查。

### 空面板不都是故障

「429 速率」在没触发限流时本来就该是空的。面板上加了 `description` 说明这一点，
避免下一个人把它当故障排查。判断标准是：**稳定指标（up / jvm / 请求数）必须有数，
事件型指标（429、5xx）只在事件发生时有数**，脚本对两类分别断言。

### 负向验证

```bash
python3 - <<'PY'
import json, pathlib
p = pathlib.Path("deploy/grafana/dashboards/yichen-overview.json")
d = json.loads(p.read_text())
for panel in d["panels"]:
    if isinstance(panel.get("datasource"), dict):
        panel["datasource"]["uid"] = "bogus-uid"
p.write_text(json.dumps(d, ensure_ascii=False, indent=2))
PY
sleep 35          # provisioning 的 updateIntervalSeconds 是 30，会自动重载
python3 scripts/verify-grafana.py    # 必须出现 8 条 HTTP 404
```

恢复文件后再等 35 秒即可回到 11/11，不需要重启 Grafana——顺带证明热重载可用。

## 库存缓存一致性怎么验（verify-cache.py，8 项，约 50 秒）

```bash
python3 scripts/verify-cache.py                        # 5 轮并发，本地 60 秒
CACHE_ROUNDS=3 python3 scripts/verify-cache.py         # CI 用的轮数
```

库存查询缓存 `yichen:inventory:<productId>`，TTL 5 分钟。扣减和回补都调
`evictCacheAfterCommit`（事务提交后才删）。验的是这条约定真的成立，而不是代码里有这行。

| 检查 | 内容 |
| --- | --- |
| A | 查询写缓存，TTL 在 250~300 之间 |
| B | 下单扣减后 key 消失 |
| C | 扣减后再查询等于数据库 |
| D | 取消订单回补后 key 消失，值等于数据库且回到初始值 |
| E | 8 读线程 + 连续扣减，多轮后缓存值必须等于数据库值 |
| F | 50 并发同时 miss 时的打库次数（阈值 30，实测 7~10） |
| G | 查不存在的商品返回 404 且不缓存空值 |

### E 在撞什么

cache-aside 的漏洞是顺序问题，不是"忘删"：

1. 读请求 miss，查库读到旧值（扣减事务未提交）
2. 扣减提交，删缓存
3. 读请求把旧值写回

窗口只有几百微秒，只能靠压力撞。**撞不到不等于不存在**——报告结论时要写清
"在该负载下未复现"，不要写成"不会发生"。

### F / G 是记录，不是修复

- **击穿**：50 并发只打库 7~10 次，因为第一个请求写回后其余全部命中。阈值定 30 是
  粗筛，用来抓"写缓存变慢"这类退化（比如缓存服务抖动），不是要求 1 次。
- **穿透**：不缓存空值，每次打库。**有意不修**：接口要 token、productId 来自商品服务，
  而负缓存会引入"刚配好库存仍返回 404"的新坑。G 段写成断言，是为了在行为被改动时提醒。

### 负向验证

把 `InventoryService.evictCacheAfterCommit` 里 `afterCommit` 的 `cacheHelper.delete(key)`
注释掉，重新构建部署 inventory，脚本应输出：

```
[FAIL] B 扣减后缓存被删 — status=200 key=1
[FAIL] C 扣减后查询等于数据库 — 接口 60 数据库 57
```

C 那句就是线上症状：页面显示有货、数据库没有。恢复代码重建后回到 7/7。

## 为什么关单队列会挤占后面的用例（以及怎么修）

CI 里热刷新排在最后一步，它依赖"订单创建 3 分钟后被关单任务关掉"。这条链上有三个前提，
任何一个被破坏都会表现成"热刷新超时"：

1. 关单任务的阈值读的是 Nacos 配置（`yichen.order.timeout-minutes`），不是写死的；
2. 关单任务每轮真的能扫到目标订单；
3. 150 秒内至少跑完 2 轮。

第三点最脆。`OrderTimeoutCloseJob` 的参数是 `BATCH_SIZE=50`、`initial-delay 45s`、
`fixedDelay 60s`，查询是 `orderByAsc(id)` + `limit 50`——**每轮只关 50 单，按 id 升序**。
而目标订单是脚本刚创建的，id 最大，按 `id ASC` 排在队尾。

于是只要前面的用例留下超过 100 个待支付订单，目标订单就轮不到。第四十三轮加的
`verify-cache.py` 一个人就造 45~75 单，直接把队列排满，热刷新从"绿"变"红"。

**为什么会看不出来**：关单任务是按时跑、正常工作的，日志里没有什么异常；热刷新脚本超时后
只打了一行 `✗ 订单未被关闭`，没有 `::error::`，CI 的 annotation 是空的，步骤日志又要 admin
权限才拉得到。排查只能靠算时间。

### 修法两条，都是防御性的

**一、每个造订单的脚本自己清理。** `verify-cache.py` 在 E 段收集订单号，结束时逐个取消，
并加 H 项断言 `75/75`。取消会触发库存回补，所以库存也回到起点。

**二、热刷新脚本把队列深度打出来。** 等待循环每 30 秒查一次：

```sql
select count(*) from yichen_order.t_order
where status='PENDING_PAYMENT' and id < {目标订单id}
  and create_time < now() - interval 1 minute;
```

这个数就是"排在目标前面的待支付订单"。为 0 说明下一轮必关；为 150 说明还要等 3 轮。
预算同时放宽到 240 秒——不是为了掩盖问题，而是让"确实积压"和"配置没生效"能区分开：
真积压时打印的数会很大，配置没生效时数是 0 但订单还是关不掉。

### 验证数据

| | 待支付订单 | 热刷新 | 队列深度打印 |
|---|---|---|---|
| 修前 | 75 单 | 150s 超时 FAIL | 无 |
| 修后 | 0 单 | **11s** PASS | `0 单` |

### 还没解决的

`BATCH_SIZE=50` + 60 秒间隔 = 3000 单/小时。生产上如果订单量真的到这个量级，未支付订单的
关闭会持续落后，库存迟迟不释放，等于变相压库存。这个要按对账任务的思路改成"每轮循环多批、
到时间预算为止"，下一轮单独做。

## 关单吞吐怎么验（verify-close-throughput.py，3 项，约 75 秒）

关单任务原来有个反直觉的参数组合：`BATCH_SIZE=50` + `fixedDelay 60s` + "只取一批"，
吞吐上限 3000 单/小时。功能是对的、测试也一直是绿的——因为所有测试都只造几单，
没人试过"造 200 单会怎样"。

这个脚本就是干这个的：

1. 登录，把入库位刷到 `BACKLOG + 200`（每单扣 1 件，得够用）；
2. 通过网关下 `BACKLOG` 个订单（默认 200，CI 用 120）；
3. 直接 SQL 把这些订单的 `create_time` 挪到 16 分钟前，越过默认 15 分钟阈值；
4. 每 5 秒查一次 `CANCELLED` 数量，最多等 100 秒；
5. 断言全部关完，且库存补回 `BACKLOG + 200`。

不用改 Nacos 配置，用默认 15 分钟 + 挪 `create_time` 就行——少一个会互相干扰的变量。

### 为什么等 100 秒

关单任务 `initial-delay 45s`，如果脚本刚好在任务刚跑完后开始，最多要等一整轮 60 秒。
100 秒覆盖"一轮启动 + 执行"，超了就是真吞吐不够，不是等得不够。

### 负向验证

`MAX_BATCHES_PER_RUN` 从 10 改成 1（等效旧实现），重建 order 服务，跑 120 单：

```
[FAIL] B 一轮内全部关闭 — 只关了 100/120 单，105 秒
[FAIL] C 库存全部回补 — available=300 期望=320，有 20 件没补回
```

100 = 105 秒里跨过的两轮 × 50。改成 10 之后同样 120 单只要 11 秒。

### 这个脚本顺手解决的问题

它跑完时队列是干净的（造的单全部关掉、库存也恢复了）。排在它后面的配置热刷新不用再
担心"目标订单被积压挤到队尾"——第四十四轮那个 CI 失败的两个成因（脚本留脏数据 + 吞吐低）
到这里都收掉了。

## Redis 挂掉要怎么验（verify-redis-down.py，6 项，约 55 秒）

这个脚本会**真的 `docker compose stop redis`**，所以它在 CI 里排在最后——前面任何一步
依赖缓存的地方都会受影响。

### 为什么必须停真的 Redis

mock `cacheHelper` 抛异常只能证明"代码里有 catch"，证明不了"Redis 停了接口还在"：
连接池、Spring Data 的重连策略、Feign 层的包装都可能让异常变成另一种形态。
只有停掉进程，才能看到用户真实会遇到什么。

### 两类断言，方向相反

```
B  Redis 停 → 查库存      期望 200，且 available 等于数据库里的值
D  Redis 停 → 下单        期望 503
```

B 是 fail-open：缓存可以不用，数据不能查不到。
D 是 fail-closed：幂等锁拿不到就不能放行。

如果 B 变成 500——就是修复前的样子；如果 D 变成 200——说明幂等被静默跳过了，
这是更严重的问题（重复扣款），所以 D 断言的是 503 而不是"非 200"。

### 负向验证

把 `RedisCacheHelper.get` 的 try-catch 删掉，只重建 inventory：

```
[FAIL] B Redis 停：库存查询降级查库 — status=500 返回=None 数据库=59
```

C（商品）仍然绿，因为 product 服务跑的是修复后的镜像——这反过来证明失败点确实在
inventory 的代码路径上，不是环境问题。

### 跑完的清理

F 步恢复后下的那一单会 `POST /cancel` 取消掉，库存还回去。这个脚本适合重复跑，
不会让 1001 的库存一路下降。

## 并发抢购怎么验（verify-oversell.py，5 项，约 45 秒）

验证目标有两个：不超卖，以及流水不错位。第二个比第一个更容易被忽略——库存对了
但流水多一条少一条，对账时就说不清这笔钱去哪了。

### 最大的坑：限流会伪造"通过"

网关对 order 路由限流 **50 QPS**。第一版脚本是"库存 50、100 并发同时打"，结果：

```
[PASS] 不超卖 — 成功 50 / 库存 50，available=0
[PASS] 失败全是业务拒绝 — {429: 50}
```

看着完美，实际上是 **50 个 429**：一半请求被网关拦在门外，压根没进库存服务。
"成功 50"不是库存扣减的结果，是限流恰好放行了 50 个。

**规则：验证并发正确性时，失败的请求必须是被验证的那一层拒绝的。**
被限流拒绝、被上游 503 拒绝，都不能算数。

### 现在怎么造

- 库存降到 **20**，让库存先于限流耗尽；
- 120 个请求分 **3 批 × 40 个**，批间 1.3 秒，压在 50 QPS 以下；
- 断言收紧：失败的必须全是 **409/400**。出现 429（批次太大）或 503（链路没就绪）
  都判失败，并在提示里写清楚该调哪个参数。

脚本开头还加了 90 秒就绪等待：服务刚重启时 order→inventory 的 Feign 会 503，
那时跑出来的"成功 0"会让整轮测试空转。

### 结果与负向

| | 结果 |
|---|---|
| 120 × 1 件，库存 20 | 成功 20、失败 100 全 409、`available=0` |
| 流水 | DEDUCT 20 条 = 成功订单数 |
| 取消 | 库存回 20、ROLLBACK 20 条 |
| 40 × 2 件，库存 20 | 成功 10（上限 10） |

负向：删掉 `and available >= #{quantity}`（`available` 是普通 INT，没有 unsigned），
重建后 `available=-20`、`-60`，C/G 双红。恢复 5/5。

### 一个附带结论

`t_inventory.available` 没有 unsigned、没有 CHECK 约束。也就是说**数据库层不兜底**，
完全依赖那条 `where` 条件。这不是缺陷（条件更新是标准做法），但意味着这条 SQL
一旦被改坏，脏数据会直接落库、没有任何拦截——所以这个脚本必须常驻 CI。

## 下游卡住时会怎样（verify-feign-timeout.py，5 项，约 50 秒）

不用 tc/netem，用 MySQL 行锁造"下游卡住"：

```sql
start transaction;
select id from t_inventory where product_id = 1001 for update;
select sleep(15);
rollback;
```

这条在后台跑，然后正常下单——inventory 的条件更新会卡在这把锁上。

### 要看的是两个数，不是"通不通过"

| | 期望 | 说明 |
|---|---|---|
| 下单耗时 | 3~9 秒 | 超时生效，没有耗到 50 秒的 innodb 锁等待 |
| 库存/流水变化 | **0** | 调用方都放弃了，被调用方不该偷偷做完 |

第二个数才是重点。第一次跑的时候：

```
下单 5.0 秒返回 503    ← order 侧完全正确
库存 60→59，流水+1     ← inventory 侧把扣减做完了
```

**超时不等于失败**。对端断开只是它不等了，请求本身还在另一个线程里跑。
这次修复是把 inventory 的 `innodb_lock_wait_timeout` 压到 3 秒（小于 Feign 的 5 秒），
让被调用方先放弃。

### 顺带查出来的历史数据

脚本 D 项之后会顺带查一次孤儿流水条数：

```sql
select count(*) from yichen_inventory.t_inventory_log l
left join t_order o on l.order_no = o.order_no
where l.product_id = 1001 and l.type = 'DEDUCT' and o.id is null;
```

第一次跑就查出 **7 条**——说明这个漏洞之前已经被踩过很多次，只是没人对账。
这些数据还没清，等对账任务做出来一起处理。

### 两个时间预算必须倒挂

```
Feign read-timeout 5s  >  inventory innodb_lock_wait_timeout 3s   ✔
Feign read-timeout 5s  <  inventory innodb_lock_wait_timeout 50s  ✘ 会产出孤儿流水
```

以后加新的跨服务调用，都要检查这两层的超时是不是这个方向。

## 库存对账：孤儿流水的清理与误伤边界

第四十八轮验证了"下游卡住会留下孤儿流水"，第四十九轮做兜底任务把孤儿清掉。
难点不在回补，在**怎么确认它真的是孤儿**。

### 手跑

```bash
python3 scripts/verify-reconcile.py
```

脚本自己造孤儿（直接往 `t_inventory_log` 写一条 `type='DEDUCT'`、`create_time` 十分钟前、
订单号不存在的记录），然后打 `POST /internal/inventory/reconcile`。11 项断言：

| 段 | 验证什么 |
| --- | --- |
| A | inventory 健康检查 + 记基线（库存、RECONCILE 条数、真实孤儿数） |
| B | 孤儿流水确实落库，`real_orphan` 加一 |
| C | 对账后孤儿清零、库存 +1、RECONCILE 流水 +1 |
| D | 再触发一次：库存和流水都不动，`scanned=0`（水位生效） |
| E | 下一笔真订单，清水位重扫：它的 DEDUCT 流水被扫到但**不回补** |
| F | 取消订单、删掉造的数据、清水位 |

### 为什么必须持久化扫描水位

第一版按 id 升序、每轮固定扫 10 批 × 50 条。实跑撞上的事实：

```
DEDUCT 总条数                        2256
孤儿 OD20261211180702210001 排名      1255
孤儿 OD20261212091526910661 排名      2251
```

一轮只扫 500 条，而流水表只增不减，**每轮扫到的永远是同一批最早的 500 条正常流水**。
孤儿在 1255 和 2251 位，永远轮不到。任务跑一年也清不掉，还每轮白打 500 次 Feign。

所以水位存在 Redis，key `yichen:inventory:reconcile:cursor`。排查时可以直接看：

```bash
docker compose -f deploy/docker-compose.yml exec -T redis redis-cli get yichen:inventory:reconcile:cursor
```

想让它从头扫一遍就 `del` 这个 key。

### 水位只能推进到"连续成功"的位置

如果一条流水查订单时返回 null（order 服务不可用），水位必须停在它前面。否则这条流水被
永久跳过，库存永久少这么多。

但也不能无限停——订单服务长期挂掉时水位会卡死。所以超过 6 小时仍查不到的流水记 WARN、
放弃、推进。

负向验证：把 `skipped++` 后面那行 `handled = false` 改成 `handled = true`，单测立刻红两个
（`should_skip_and_hold_cursor_when_order_service_unknown`、
`should_advance_cursor_only_to_last_continuous_success`），并带 `::error::` 落在 CI 日志里。

### 回补为什么不会加两次

`t_inventory_log` 上有 `uk_order_product_type (order_no, product_id, type)`。
RECONCILE 流水的插入靠这个唯一索引兜底，重复跑只会拿到"已存在"，`reconcileOrphan` 返回
false，计数器不加。脚本 D 段就是在验这个。

### 查库时的正确写法

判断"还有多少真孤儿"必须排除已经回补过的：

```sql
select count(*) from yichen_inventory.t_inventory_log l
  left join yichen_order.t_order o on l.order_no = o.order_no
 where l.type = 'DEDUCT' and o.id is null
   and not exists (select 1 from yichen_inventory.t_inventory_log r
                    where r.order_no = l.order_no
                      and r.product_id = l.product_id
                      and r.type = 'RECONCILE');
```

只写 `l.type='DEDUCT' and o.id is null` 会把回补过的也算进去，数字永远是 7。

### E 段为什么要改 create_time

E 段验的是"订单真的存在时，它的 DEDUCT 流水不能被回补"。但刚下的单，流水是**刚刚**写的，
对账的 5 分钟安全窗会把它挡在外面——扫都扫不到，就谈不上"不回补"，断言是空转。

本地库里有 2256 条历史流水，`scanned` 永远非零，看不出问题；CI 是全新库，最早的流水才
5.9 分钟，`scanned=0`，这一项直接红。

所以 E 段先把流水的 `create_time` 挪到 10 分钟前，再清水位重扫：

```sql
update yichen_inventory.t_inventory_log
   set create_time = now() - interval 10 minute
 where order_no = '<刚下的单>' and product_id = 1001 and type = 'DEDUCT';
```

**教训**：验"时间窗"相关的逻辑时，测试数据的时间戳必须显式造，不能依赖"库里本来就有老数据"。

### 读 CI 失败原因的正确端点

```bash
# 列表里的 output.annotations 永远是空的
curl -s ".../commits/<sha>/check-runs"

# 真正有数据的是这个
curl -s ".../check-runs/<check_run_id>/annotations"
```

步骤日志（`actions/jobs/<job_id>/logs`、artifact zip）都要仓库 admin，公开仓库也一样拿不到。
所以脚本里每一处失败都必须 `print("::error::...")`，否则 CI 红了等于没说话。

## 主动查单：回调丢失的兜底

回调是"对方来告诉你"，会丢；查单是"我去问对方"，不会丢。这一节验的是兜底那条路。

### 手跑

```bash
python3 scripts/verify-pay-query.py
```

三个场景**一起造、只等一轮**（各等 75 秒就是 225 秒，CI 扛不住）：

| 场景 | 造法 | 期望 |
| --- | --- | --- |
| 回调丢失 | 下单 → `confirmPaid` → 支付单时间前移 5 分钟 | 订单 PAID、支付单 PAID、`DEDUCT=1 ROLLBACK=0` |
| 订单已取消后收款 | 下单 → 取消 → `confirmPaid` → 时间前移 | 支付单 PAID、**自动建退款单** |
| 超出时间窗 | 下单 → `confirmPaid` → 时间前移 40 分钟 | 订单仍 PENDING_PAYMENT（不查） |

`confirmPaid` 是 `POST /internal/mock-channel/trades/{paymentNo}?amount=X`，直连 8205 带
`X-Internal-Key`。它只把"渠道侧状态"标记为已收款，**不推送回调**——这就是回调丢失。

### 为什么必须倒序 + 时间窗

曾经是 `orderByAsc(id) + limit 50`。实跑数据：

```
WAIT_PAY 支付单总数       1784
新单的排名                1784
其中订单已 CANCELLED      1779   ← 关单时没同步关支付单留下的僵尸
```

每轮扫最老的 50 条，全是僵尸，新单永远在队尾。日志清一色 `扫描=50 补单=0`。

修完 `扫描=2 补单=1`。查 SQL 要带上两个边界：

```sql
select * from yichen_payment.t_payment
 where status = 'WAIT_PAY'
   and create_time < now() - interval 2 minute     -- 下限：用户可能正在付
   and create_time > now() - interval 30 minute    -- 上限：订单早就超时关单了
 order by id desc limit 50;                        -- 倒序：最新的先问
```

### 和库存对账是同一个 bug 模式

第五十轮（主动查单）和第四十九轮（库存对账）撞的是同一件事：**分页从头扫 + 表只增不减**。
两处的修法不一样，因为语义不同：

| | 库存对账 | 主动查单 |
| --- | --- | --- |
| 一条记录要扫几次 | 一次（回补后就该消失） | 每轮都扫（用户可能刚付） |
| 游标 | 跨轮持久化到 Redis | 只在单轮内翻页，轮间重置 |
| 排序 | 正序（历史孤儿也要清） | 倒序（新单优先） |

判断标准是：**这条记录处理完之后还会不会再需要处理**。不会再需要 → 持久化游标；还会 → 时间窗 + 倒序。

### 负向验证

把 `yichen.payment.query.max-age-minutes` 改成 120，E 段两项立刻红：

```
✗ 超出时间窗的单不被查  订单状态 PAID，说明 max-age-minutes 没生效
✗ 超窗口的支付单保持 WAIT_PAY  PAID
```

### 脚本就绪探测不能只看 /actuator/health

payment 刚重建时网关健康，但 order 侧 Feign 熔断还没恢复，第一单直接 503，脚本在造场景
阶段就崩。现在用一个探针单把 order→payment 整条链路走通再开始（最多等 90 秒，失败会打
`::error::`）。

### 1779 条僵尸支付单从哪来

订单超时关单时只改订单状态，没有同步关支付单。这些记录不影响正确性（时间窗外，不再被查），
但会污染统计口径。彻底的修法是关单时跨服务调 payment 的关闭接口——留给下一轮。

## 关单与支付单同步

超时关单和用户取消都只改订单表。支付表不动，就留下"订单 CANCELLED、支付单 WAIT_PAY"的
僵尸单——它们是主动查单队列里的死重，而且每天都在新增（实测库里积到 1786 条）。

### 手跑

```bash
python3 scripts/verify-close-sync.py     # 约 130 秒
```

三个场景一起造，只等一轮关单任务：

| 场景 | 造法 | 期望 |
| --- | --- | --- |
| 超时未付 | 下单 → 订单 `create_time` 前移 16 分钟 | 订单 CANCELLED、支付单 CLOSED |
| 超时但渠道已收款 | 下单 → `confirmPaid` → 订单时间前移 | 订单 PAID、支付单 PAID、**无退款单** |
| 主动取消 | 下单 → `POST /orders/{no}/cancel` | 订单 CANCELLED、支付单 CLOSED |

外加两项守门断言：僵尸单计数前后不变、库存与订单状态对得上（已付那单净扣 1，其余净 0）。

### close 接口的顺序为什么是"先问渠道再改库"

| 渠道 | 支付单 | 动作 | 返回 |
| --- | --- | --- | --- |
| 已收款 | 任意 | `applyChannelPaid` 补成 PAID | `status=PAID` |
| 无此交易 | WAIT_PAY | 条件更新 → CLOSED | `closed=true` |
| 查询失败 | WAIT_PAY | 抛 503 | 让关单任务跳过 |

只查库是不够的：库里 WAIT_PAY 不代表渠道没收到钱，回调可能正在路上。只关库不关渠道，
用户还能在收银台付第二笔。

### 两侧顺序相反，是有意的

| | 超时关单任务 | 用户主动取消 |
| --- | --- | --- |
| 顺序 | close → markCancelled | markCancelled → close |
| 为什么 | 批量任务可重试，关闭是关单的前置条件 | 用户点了取消就得取消，不能被支付服务抖动卡住 |
| close 失败 | 跳过这一单，下一轮再来 | 记 ERROR，取消照常生效；支付单还在查单窗口内，真付了会退款兜底 |

### 负向验证

去掉关单任务里的 close（直接 `markCancelled`），4 项红：

```
✗ D 超时未付：关单同时关支付单 — order=CANCELLED payment=WAIT_PAY
✗ E 超时但渠道已收款：改为补付，不关单 — order=CANCELLED payment=WAIT_PAY 退款单=0
✗ F 没有新增僵尸支付单 — 1785 → 1787，多了 2 条
✗ G 库存与订单状态对得上 — 60 → 60 期望 59
```

E 是最重的一条：钱收了、单关了、退款单 0 条。

### 历史僵尸怎么查

```sql
select o.status, count(*)
  from yichen_payment.t_payment p
  left join yichen_order.t_order o on p.order_no = o.order_no
 where p.status = 'WAIT_PAY'
 group by o.status;
```

`CANCELLED` 那一行就是僵尸数量。它们是存量的历史数据（本轮只保证不再新增），
清理需要单独处理。

### 关单之后用户又付了钱

支付单被置 CLOSED 之后仍可能收到钱：收银台没关、渠道延迟、回调迟到。这时候**不能拒**——
拒绝了，钱在渠道、账上"已关闭"，没有任何人会去退它。

`applyChannelPaid` 对 CLOSED 的处理是"改判"而不是"拒绝"：

| 支付单状态 | 收到已收款回调 | 结果 |
| --- | --- | --- |
| WAIT_PAY | 金额一致 | → PAID，发事件 |
| PAID | 任意 | 幂等返回，不发事件 |
| CLOSED | 金额一致 | **→ PAID，发事件**，订单侧对已取消订单建退款单 |
| CLOSED | 金额不一致 | 抛 `PAYMENT_AMOUNT_MISMATCH`，留给人工 |

验这条的是 `scripts/verify-pay-close-race.py` 的 A 段（订单已关单 → 回调 → 自动退款）。
它第一次在 CI 上就是红的：那版代码对 CLOSED 直接 409，脚本拿到的正是
`{"code": 5002, "message": "支付单状态不允许该操作"}`。

单测对应 `PaymentChannelPaidTest#revivesClosedPaymentWhenMoneyArrivesLate`；
旧用例 `rejectsClosedPayment` 已删除——它把错误行为当成了正确断言。

### 主动查单必须同时扫 WAIT_PAY 和 CLOSED

关单把支付单置成 CLOSED 之后，用户仍可能在渠道付款。如果查单的 SQL 只写
`status = 'WAIT_PAY'`，这批单就彻底没人问了——`verify-pay-query.py` 的场景二
（先取消、后收款）第一次就是这么红的。

```sql
select * from yichen_payment.t_payment
 where status in ('WAIT_PAY', 'CLOSED')      -- 两种都要问：钱可能在任何一种状态下到达
   and create_time < now() - interval 2 minute
   and create_time > now() - interval 30 minute
 order by id desc limit 50;
```

扫到 CLOSED 且渠道已收款 → `applyChannelPaid` 改判 PAID → 订单侧对已取消订单退款。

判断标准不是"这个状态还开着吗"，而是"这笔钱还有可能到吗"。

## 存量僵尸支付单清理（scripts/verify-zombie-cleanup.py，10 项）

第五十一轮把关单和支付单接上了，不再新增僵尸单；但库里那近两千条老记录还在。它们不影响
正确性（时间窗早过，主动查单不会再问），却让所有"待支付单数量"失真。清它们的难点不是
写 UPDATE，而是**怎么证明没清错**。

### 为什么不写 UPDATE

跨库、跨服务判断放在一条 SQL 里，等于把"订单是不是真关了"交给一个没人复核的语句；改错
没有回滚、没有记录，下次出问题还是靠猜。这里逐条去问订单服务，确认之后才关，每条留一行
`t_payment_status_log`。

### 三态判定：MISSING ≠ 不可用

`GET /internal/orders/{orderNo}/status` 返回 `OrderStatusDTO`，有三条路径：

| 情况 | 返回 | 清理任务 |
| --- | --- | --- |
| 订单存在 | 真实状态（CANCELLED / PENDING_PAYMENT / PAID …） | 只有 CANCELLED 才清 |
| 订单不存在 | `status="MISSING"` | 清，记 `ORDER_MISSING` |
| 服务不可用 | 整个对象 `null` | **跳过**，不动 |

最后一行是关键：Feign 熔断返回的兜底也是 `Result.ok(null)`，所以"不知道"绝不等于"可以
清"。连续 20 次查不到（`UNKNOWN_ABORT_THRESHOLD`）就认为订单服务挂了，本轮直接收工，
免得一轮白打几百次、日志刷屏。

### 三条安全线

1. `min-age-minutes`（默认 60）只动老单——正在付款的单肯定在 60 分钟内建的；
2. 订单查不到就跳过；
3. `closeAsZombie` 是条件更新 `WAIT_PAY → CLOSED`，0 行说明用户刚付款，不算关闭。

### 脚本验的 10 件事

| 项 | 造什么 | 断言 |
| --- | --- | --- |
| A | 探针单 | 下单链路 order→payment 打通 |
| B | 取消×3（含一条订单号指向不存在订单）+ 在途单 + 已付但挂着 WAIT_PAY | 5 条都是 WAIT_PAY |
| C | 先按 `minAgeMinutes=60` 跑 | 这 5 条一条都不动（时间窗挡住新单） |
| D | 放开 `minAgeMinutes=0`，反复触发直到 `closed=0` | 能收敛，不卡在同一批 |
| E | — | z1/z2/z5 → CLOSED |
| F | — | 在途单仍是 `WAIT_PAY` + 订单 `PENDING_PAYMENT` |
| G | — | 已付单仍是 `WAIT_PAY` + 订单 `PAID`，留给人工 |
| H | — | 流水 `ORDER_CANCELLED` / `ORDER_MISSING` 对得上 |
| I | 再清一轮 | `t_payment_status_log` 总量 = 去重后数量（唯一键生效） |
| J | — | 订单状态与库存都没被清理任务改动 |

### 第一版脚本为什么是假红

第一版断言"跑一次就清掉 z1/z2/z5"，结果 D 项只扫了 400 条就停：正序游标从 id 最小
开始，新造的 5 条（id 最大）排在 1786 条存量之后，第一轮根本轮不到。

这不是脚本写错，是真实现象——**存量清空需要多轮**。改法是把 D 项改成"反复触发直到
`closed=0`"，顺带验了件更重要的事：每轮关闭的单会从候选里消失，游标天然向前推进，
不会像第四十九轮的库存对账那样卡在最早那批。实跑：第 1 轮 400 条、第 2 轮 699 条，
逐轮推进直到收敛。

### 负向验证

把 `resolveReason` 里的 `CANCELLED` 判断删掉，任何"订单存在"的支付单都当成可清：

```java
// 错误版本
return REASON_ORDER_CANCELLED;
```

重建镜像后重跑，**F、G 两项变红**（`z3 payment=CLOSED order=PENDING_PAYMENT`、
`z4 payment=CLOSED order=PAID`），8/10 通过。恢复代码后回到 10/10。

这两项红得正好——它们守的是"在途单不能被清"和"已付单必须人工看"，
是整个任务最不能错的两条。

### 一个副作用要知道

`PaymentZombieCleanupJob` 的 `initial-delay` 是 90 秒、`interval` 是 300 秒，服务一启动
就会自己跑。本机实跑时它先于脚本清掉了 598 条老单（`min-age=60` 挡不住历史数据）。
CI 里集成 job 跑约 930 秒，这个任务会执行多轮；其他脚本造的都是分钟级新单，被
`min-age` 挡住，所以不受影响——但如果哪天发现有脚本的计数断言开始波动，先看这里。

## 支付服务调下游的纪律（scripts/verify-payment-feign-timeout.py，8 项）

payment 到第五十二轮才第一次成为 Feign 调用方（清理僵尸单要问订单状态）。之前的
`application.yml` 里一段 `spring.cloud.openfeign` 都没有——不是"配得少"，是**完全没配**。

### 默认值的三个坑

| 没配的 | 默认 | 后果 |
| --- | --- | --- |
| `read-timeout` | 60 秒 | 一次状态查询最坏等一分钟 |
| 时间预算的检查位置 | 批末 | 一批 100 条，一条卡住，20 秒预算失效 |
| `task.scheduling.pool.size` | 1 | 三个 `@Scheduled` 共用一个线程 |

第三条最要命：主动查单、退款重试、僵尸清理抢同一个线程。清理卡在下游超时上时，
**退款重试跟着停摆**。这一点用 `/actuator/threaddump` 看线程名，是最直接的证据：
只看到 `scheduling-1` 就是池大小 1，看到 `scheduling-1/2/3` 才是真的分开了。

### 怎么稳定复现"下游慢"

真出问题时才验证超时，等于赌运气。所以给 order 的内部状态接口加了一个开关：

```yaml
yichen.order.internal.status-delay-millis: 0   # 默认 0，不生效
```

实现上**每个请求现读 `Environment`**，不从构造器注入——Nacos 改完立刻生效，
不用重启 order。脚本把它设成 5000，大于 payment 的 2 秒超时：

- 超时生效 → 每次调用失败，`closed=0`
- 超时没生效 → 每次 5 秒后"成功"，20 条全被清掉

两种结果不会混淆。

### 脚本验的 8 件事

| 项 | 做什么 | 断言 | 实测 |
| --- | --- | --- | --- |
| A | 探针单 | 下单链路就绪 | 通过 |
| B | 造 20 条僵尸单 | 20 条 WAIT_PAY | 通过 |
| C | 延迟 5 秒后触发清理 | HTTP 200，不崩 | 通过 |
| D | — | `closed=0`（慢下游一条都关不掉） | 扫描=10 跳过=10 |
| E | — | 整轮 < 35 秒 | 20.2 秒 |
| F | 再跑两轮 | 熔断开闸，第 3 轮 < 8 秒 | 0.2 / 0.2 秒 |
| G | 读 threaddump | 三个 `scheduling-*` 线程 | 1 / 2 / 3 |
| H | 延迟撤掉 | 20 条全 CLOSED | 0.8 秒 |

### 两个真缺陷

**一、开了熔断，服务起不来。**

```
No fallbackFactory instance of type OrderInternalClientFallbackFactory
found for feign client orderInternalClient
```

`OrderInternalClientFallbackFactory` 标了 `@Component`，但它在 `com.yichen.api.client`，
payment 的组件扫描根是 `com.yichen.payment`。inventory 用同一个 client 却没事，
因为**inventory 没开 circuitbreaker**：legacy 模式下工厂是内部 new 的；一旦开熔断，
`FeignCircuitBreakerTargeter` 改成按类型去容器找 bean。修法是启动类加
`scanBasePackages = {"com.yichen.payment", "com.yichen.api"}`。

**二、read-timeout 写了也轮不到。**

负向验证（删掉 `read-timeout`）时脚本**还是绿的**。查日志：

```
java.util.concurrent.TimeoutException: TimeLimiter 'OrderInternalClientstatusOfString'
recorded a timeout exception.
```

Spring Cloud CircuitBreaker 每次 Feign 调用都会套一个 TimeLimiter，**默认 1 秒**。
1 秒比 2 秒早到，所以我以为在验读超时，实际验的是 TimeLimiter。修法是显式配
`resilience4j.timelimiter.timeout-duration: 2s`，两个值对齐——不是为了改行为，
是为了排查时能一眼对上。

### 负向验证

| 注入的缺陷 | 变红的项 | 得分 |
| --- | --- | --- |
| `read-timeout` 和 `timelimiter` 都放宽到 60 秒 | D（closed=4）、F（每轮 20.2 秒） | 6/8 |
| 删掉 `spring.task.scheduling.pool.size` | G（只剩 scheduling-1） | 7/8 |

D 和 F 一起红是对的：超时被放宽后，慢调用会"成功"，既不触发熔断也不会被放弃——
这正是没配超时时的真实状态。

### 单测

- `stopsAtTimeBudgetEvenInsideOneBatch`：一批 100 条、每条 15ms、预算 60ms，
  断言只问了几条。预算如果只在批末检查，会跑满 1.5 秒。
- `keepsGoingAfterOneCallTimesOut`：一条抛异常算跳过，后面那条照样处理完。

payment 68 → 70，总 196 → 198。

## 退款渠道超时（scripts/verify-refund-timeout.py，10 项）

退款最怕的不是失败，是**不知道成没成**。

### 为什么要单独一个状态

原逻辑把渠道异常都当失败：`recordFailure` 累加 attempts，未到上限下一轮自动重试。
这条规则对"渠道明确拒绝"是对的，对"超时"是灾难——超时可能意味着钱已经退出去了，
自动重试就是第二次退款。

所以 `UNKNOWN` 不是 `FAILED` 的变体，语义完全不同：

| 状态 | 含义 | 会不会自动重试 |
| --- | --- | --- |
| `REFUNDING` | 明确失败，还没到上限 | 会 |
| `FAILED` | 失败次数到上限 | 不会，转人工 |
| `UNKNOWN` | 渠道超时，结果未知 | **不会**，必须人工对账 |

`findRetryable` 只捞 `REQUIRED` / `REFUNDING`，所以 UNKNOWN 天然出队。

### 时间边界的两个数

| 配置 | 默认 | 为什么是这个值 |
| --- | --- | --- |
| `yichen.refund.channel-timeout-millis` | 5000 | 渠道调用的硬上限 |
| `EXECUTION_LEASE_SECONDS` | 60 | 执行租约 |

两者必须满足 **超时 < 租约**，构造器里强校验，配错启动失败。理由：租约到期别的线程
就能抢同一张单，如果超时比租约长，等于"第一个线程还在等渠道，第二个线程已经又打了一次"。

### 10 项断言

| 项 | 断言 | 实测 |
| --- | --- | --- |
| A | 支付链路就绪 | 通过 |
| B | 渠道正常能退成 | REFUNDED，0.1 秒 |
| C | 超时接口回"结果未知" | HTTP 502，5.0 秒 |
| D | 状态落在 UNKNOWN | attempts=1 |
| E | 超时真的生效 | 5.0 秒返回（渠道要 8 秒） |
| F | 退出自动重试队列 | 与 `findRetryable` 同条件查询为 0 行 |
| G | 再执行被拒 | HTTP 409 |
| H | 人工落成 REFUNDED | refund_time 已写 |
| I | 已收尾的不能再改 | HTTP 409 |
| J | 能查到悬着的笔数 | `unknown/count` |

### 负向验证

把 `callChannel(refund)` 换回 `refundGateway.refund(...)` 裸调用：

**C / D / E / G / H 五项红**，5/10。E 项的失败信息最直接：
`8.1 秒 —— 跟着渠道等完了，超时没生效`。

F 项在负向下仍然绿，因为单被标成 REFUNDED 了，本来也不在重试队列——
这说明 F 单独看不够强，D 才是主断言。

### 坑：Nacos 删配置不会回滚客户端

脚本第一版收尾走 `DELETE /nacos/v1/cs/configs`。删完之后客户端 Environment 里
还是 8000，`verify-refund.py` 立刻 7 项红（所有退款都被判超时）。

Nacos 的删除只是服务端没数据了，不产生"变更推送"。收尾必须发布一份显式的
`delay: 0`。这也意味着：线上把某个配置从 Nacos 删掉，服务不会回到代码里的默认值，
而是保持最后一次读到的值——排查配置问题时容易看错。

### 单测（4 个）

- `executeMarksUnknownWhenChannelTimesOut`：渠道 sleep 2 秒、超时 200ms →
  `markUnknown` 被调用，`recordFailure` 与 `markRefunded` 都没被调用。
- `executeRefusesUnknownRefund`：UNKNOWN 状态直接拒绝，渠道零调用。
- `resolveUnknownOnlyAcceptsFinalStatus`：只认 REFUNDED/FAILED，且只能从 UNKNOWN 改。
- `rejectsChannelTimeoutNotShorterThanLease`：超时 ≥ 租约时构造直接抛异常。

payment 70 → 74。

### 附：verify-redis-down.py 的时间窗（第五十四轮补）

原脚本在 `docker compose stop redis` 之后写死 `sleep(3)`，认为 3 秒足够让连接池
把坏连接暴露出来。实测不够：

```
B 项：等了 8.0 秒才降级成功
C 项：等了 8.1 秒
```

判定逻辑改成轮询后：

| 项 | 等待上限 | 容错策略 |
| --- | --- | --- |
| B 库存降级 | 20 秒 | 探到 `200 且等于 DB 值` 为止 |
| C 商品降级 | 20 秒 | 探到 200 为止 |
| D 下单 fail-closed | 重试 6 次 × 2 秒 | 只容忍 500（瞬态），200 立刻判死，503 才通过 |
| E 缓存回写 | 25 秒 | 探到 key 存在且 TTL > 0 |
| F 下单恢复 | 20 秒 | 每 2 秒下一次单，成功即停（幂等 key 每次不同） |

D 的容错是有边界的：500 说明服务端还在用坏连接抛别的异常，可以等；200 说明幂等
真没守住，必须红。这条边界不能放宽，否则"降级"能验成"业务照跑"。

## 退款重试不饿死（scripts/verify-refund-retry-fairness.py，7 项）

### 问题形态

```sql
where status in ('REQUIRED','REFUNDING') and attempts < 3
order by id asc limit 50
```

id 是雪花号，永不变。队头那 50 笔一旦长期失败，每轮都会被重新选中，后面的单
一次也轮不到。这类 bug 不会报错、不会告警，只会表现为"有些退款单放了几天没动静"。

### 对照数据必须反向排

要验证"排序键换了"，构造的数据必须让两种排序选出**不同的行**：

| 单号 | id | update_time |
| --- | --- | --- |
| `RF-FAIR-ORD-00` | 最小 | 141 分钟前（较新） |
| `RF-FAIR-ORD-59` | 最大 | 200 分钟前（最老） |

- 旧逻辑 `order by id asc` → 取 `ORD-00 ~ ORD-49`
- 新逻辑 `order by update_time asc` → 取 `ORD-10 ~ ORD-59`

如果 id 和 update_time 同向排，两种逻辑选出的 50 笔完全一样，脚本必然假绿。
第一版就是这么写的，跑出来 C/D 红，改了两行数据排列才真正有区分度。

### 7 项断言

| 项 | 断言 | 实测 |
| --- | --- | --- |
| A | 重试接口就绪 | scanned=0 |
| B | 60 笔可选单入库 | REFUNDING=60 |
| C | 一轮取最老的 50 笔 | scanned=50，恰好 ORD-10~59 |
| D | 最新的 10 笔原封不动 | 仍是 ORD-00~09 |
| E | min-gap 拦住刚更新的单 | scanned=0 |
| F | update_time 挪旧后立刻处理 | scanned=3 done=3 |
| G | 清理干净 | 0 条残留 |

E 项在跑之前要先把上一段剩下的 10 笔删掉，否则 scanned 会是 10（那一轮把老单做完了），
断言 `scanned == 0` 就不成立——这是脚本自身的数据隔离，不是被测代码的问题。

### 负向验证

把 `orderByAsc(updateTime)` 换回 `orderByAsc(id)`，重建 payment：

**C/D 红**，5/7。C 的失败信息："scanned=50 已退款 50 笔，其中 ORD-00/01/02…
（期望恰好是 ORD-10~59）"——一眼能看出是按 id 而不是按时间。

### 手动触发接口

`POST /internal/refunds/retry/run`（`X-Internal-Key`），返回
`{"scanned":50,"done":50,"skipped":0}`。定时任务和它共用 `RefundRetryRunner.runOnce()`。

注意这个接口要**直连 payment 服务（8205）**，走网关 8088 会被 JWT 过滤器挡成 401——
`/internal/**` 在网关后面还要过人脸那层，验证脚本没必要牵进去。

### 单测（5 个，`RefundRetryRunnerTest`）

- `skipsWhenNothingPending`：空列表不调渠道。
- `retriesEveryPendingRefund`：3 笔全做，`Summary(3,3,0)`。
- `continuesBatchWhenOneRefundFails`：单笔抛异常不中断，`done=1`。
- `passesMinGapToQuery`：`min-gap` 一路传到查询——传错了排序再对也会反复重试同一批。
- `stopsWhenBudgetAlreadyExhausted`：预算为负时一笔都不打渠道，`skipped=3`。

排序本身不在单测里断（那是 SQL 行为），交给上面这个实跑脚本。payment 74 → 76。

## 查询计划体检（scripts/verify-query-plan.py，8 项）

### 为什么需要单独一行脚本

`EXPLAIN` 在几十行数据上永远"没问题"——优化器随便选一个方案都很快。所以脚本自己造
10 万行真实分布的数据（REFUNDED 80% / FAILED 15% / REFUNDING 5% / REQUIRED 5%），
在接近真实规模下看执行计划。

### 三种索引的实测

| 索引 | key | 排序 | 20 万行耗时 |
| --- | --- | --- | --- |
| `idx_status`（原状） | idx_status | filesort | 75 ms |
| `(status, update_time)` | idx_status_update | filesort | 78 ms |
| `(update_time)` | idx_update_time | 无 | 3.0 ms |

复合索引那行是关键结论：`status IN (a, b)` 拆成两个区间后，合并结果不保证按第二列
全局有序，所以第二列**不能**提供排序能力。只有等值条件（`status = a`）才行。

### 8 项断言

| 项 | 断言 | 实测 |
| --- | --- | --- |
| A | `idx_update_time` 存在 | 单列 |
| B | 造 10 万行 | 分布真实 |
| C | EXPLAIN 选 `idx_update_time` | rows≈5 万 |
| D | 没有 filesort | 排序由索引顺序提供 |
| E | 返回 50 行且都合规 | 全是待退款、attempts<3 |
| F | 忽略索引后慢 3 倍以上 | 3.9ms vs 109.8ms（28 倍） |
| G | 对照组出现 filesort | rows≈1 万 |
| H | 清理 | 0 残留 |

### 自校准的耗时断言

CI 机器快慢差 3 倍很常见，写死"必须 < 20ms"要么假红要么放水。脚本改成拿同一台机器
上"同一查询 + `IGNORE INDEX`"当对照，断言倍数。这样在任何机器上都成立。

实现细节：查询包进 `SET @c = (SELECT COUNT(*) FROM (...) x)`，让业务结果不回显，
否则 `SHOW PROFILES` 的输出里会混进结果行，按"第一列是数字"解析就会把某个
`refund_no` 当耗时（第一版就是这么崩的）。耗时取服务端 profiling，避免 mysql
客户端启动那几十毫秒的噪音。

### 负向验证

把索引换成 `(status, update_time)`：

**A/C/D 红**，2/5。D 的信息："排序仍在内存里做，行数一多就会拖慢"。

脚本在 A 失败后不立即退出，就是为了让 C/D/F 一起给出证据；但 F 用的是
`IGNORE INDEX (idx_update_time)`，索引不存在时这条会直接报 1176，
所以索引缺失时跳过 F/G 而不是判红——A/C 已经说清楚问题了。

### 本次结论

- 排序键必须在索引首列，否则 MySQL 一定 filesort。
- 加索引前先 `EXPLAIN`，别按直觉加复合索引。
- 待查：`t_payment.findStaleWaiting`（`status IN (...) + create_time 范围 + order by id desc`）
  用的 `idx_status_create` 提供不了 id 顺序，多半同样 filesort，留到下一轮。

## 主动查单的执行计划（scripts/verify-query-plan.py I~M，共 13 项）

### 问题形态

```sql
where status in ('WAIT_PAY','CLOSED') and create_time between ...
order by id desc limit 50
```

`EXPLAIN` 选的是 `PRIMARY` + `Backward index scan`，`rows_examined≈100899`，
20 万行上 **404 ms**。优化器按 `filtered=0.14%` 估算"扫 141 行就够"，但满足条件的行
集中在时间窗口里，倒序按 id 扫时分散在整张表，实际要扫 10 万行才凑够 50 条。

### 三种方案

| 方案 | 计划 | 耗时 |
| --- | --- | --- |
| `order by id desc`（原） | PRIMARY 反向扫，rows≈10 万 | 404 ms |
| `FORCE INDEX + 原排序` | 索引 + filesort 2896 行 | 14 ms |
| `order by create_time desc, id desc` | 自动选 idx_status_create | 12.5 ms |

第三种最干净：不改索引、不加 hint，只是让排序键落在索引里。

### 游标与排序键必须同构

排序键改了，游标就得跟着改，否则跨秒边界会漏单或重复：

```sql
and (create_time < :before_create_time
     or (create_time = :before_create_time and id < :before_id))
```

`PaymentQueryJob` 记住末行的 `(create_time, id)`。单测
`should_not_page_when_last_row_lacks_create_time` 盯住"末行没有 create_time 就不翻页"，
防的是游标原地打转的死循环。

### I~M 断言

| 项 | 断言 | 实测 |
| --- | --- | --- |
| I | 造 20 万支付单 | 2 万落在最近 60 分钟 |
| J | 走 idx_status_create | rows≈2896（原 100899） |
| K | IGNORE INDEX 后慢 5 倍以上 | 60ms → 522ms（9 倍） |
| L | 僵尸清理没有 filesort | PRIMARY，rows≈10 万 |
| M | 清理 | 两表都无残留 |

K 的阈值定 5 倍而不是 3 倍：负向（换回 `order by id`）时倍数是 2.7 倍，
正向是 9~15 倍，5 倍两侧都留了余量。

### 负向验证

把脚本里的 PAY_QUERY 换回 `order by id desc`：

**J/K 红**，11/13。J 的信息："实际用了 PRIMARY，rows≈100969（主键倒序扫会在积压时扫穿全表）"。

注意：脚本里的 SQL 是代码的**手写副本**，改 `PaymentPersistService` 时要同步改脚本。
这也是这类"验证执行计划"脚本的固有代价——它验的是 SQL 形状，不是 Java 代码。

### 造数必须带走

第一次跑 `verify-pay-query.py` 有 1 项失败，原因是手工造来测 EXPLAIN 的 20 万支付单
还留在库里，2 万笔落在查单窗口内，把真实测试单挤到了 500 笔之后。
脚本自己清理干净后 12/12。

`verify-query-plan.py` 的 M 项就是盯这个：两表都必须 0 残留。

## 体检脚本必须自己收走造数（scripts/verify-query-plan.py）

### 为什么

这个脚本一次往 `yichen_payment` 里塞 30 万行（10 万退款 + 20 万支付），用来把执行计划
的差异放大到看得见。清理原本只在三个显式调用点：开头、造数失败时、末尾。
**中间任何一次 `sql()` 抛异常，30 万行就留在库里了。**

这不是假想。上一轮我手工造的 20 万行支付单留了一天，把 `verify-pay-query.py` 里真实的
测试单挤到了 500 笔之后，那一次跑出 11/12 的假红。

### 改法

```python
def main():
    stale = cleanup()
    if stale:
        print("  注意：清掉了上次留下的 {} 行造数（上一次没跑完？）".format(stale))
    try:
        return run_checks()
    except KeyboardInterrupt:
        print("\n中断，正在清理造数…")
        return 130
    finally:
        cleanup()
```

四点：

1. 清理放进 `finally`，所有 `return finish()` 早退点都覆盖。
2. `cleanup()` 返回删掉的行数，开跑先报出来——残留是"上一次没跑完"的信号，不该默默清掉。
3. `SIGTERM` 转 `KeyboardInterrupt`：CI 超时和 `timeout` 发的是 TERM，不转的话 finally 不跑。
4. `SIGINT`（Ctrl-C）在非交互 shell 的后台任务里会被忽略，所以 TERM 这条必须单独处理。

### 故障注入验证

在造完 20 万支付单之后插一句 `raise`，模拟 EXPLAIN 阶段挂掉：

| 版本 | 退出码 | t_payment 残留 |
| --- | --- | --- |
| 无 finally | 1 | 200000 行 |
| 有 finally | 1 | 0 |

残留检测：手工塞 500 行 `RF-QP-LEFTOUT-`，脚本第一行打印
"注意：清掉了上次留下的 500 行造数（上一次没跑完？）"，随后 13/13。

### 这条在本机验不了

`SIGTERM` → `KeyboardInterrupt` 无法在这个执行环境里验证：`kill` 送不进子进程。
`kill -TERM` 一个 `sleep 20`，耗时仍是 20 秒；从 Python 里 `Popen.send_signal(SIGTERM)`
也观察不到 handler 触发。代码语义正确（PEP 475），但本地没有证据，不能宣称验证过。

**同类脚本（`verify-pay-query.py`、`verify-zombie-cleanup.py` 等）也都有造数，
清理时机同样只有显式调用点。** 本轮只改了大头这一个，其余留待需要时再逐个核对。

## 主动查单的时间预算（scripts/verify-query-budget.py，6 项）

### 缺陷形态

```java
for (int batch = 0; batch < maxBatches; batch++) {
    List<PaymentEntity> waiting = findStaleWaiting(...);
    for (PaymentEntity p : waiting) { queryAndApply(p); }   // 一整批
    if (System.currentTimeMillis() >= budgetEnd) break;     // 才检查预算
}
```

一批 50 笔 × 渠道读超时 2 秒 = 100 秒，预算是 20 秒。等批末再检查，预算不存在。

同一个服务里的 `PaymentZombieCleanupJob` 早就做对了（每条之前检查），注释写着原因。
这说明"知道该怎么做"和"每处都做到"是两件事。

### 改法

预算检查下沉到每一条之前，`scanned` 逐条累加，`runOnce()` 返回
`{scanned, paid, truncated}`。执行体抽成 `PaymentQueryRunner`（对照 `RefundRetryRunner`），
定时壳只剩 `@Scheduled`，并补 `POST /internal/payments/query/run` 供手工触发。

### 验证

用 `yichen.payment.mock-query-delay-millis` 让 mock 渠道每笔慢 1 秒，造 100 笔窗口内待查单：

| 场景 | 扫描 | 截断 | 耗时 |
| --- | --- | --- | --- |
| 渠道 0ms | 100 | 否 | 0.2s |
| 渠道 1000ms/笔 | 20 | 是 | 20.0s |
| 恢复 0ms | 100 | 否 | 0.0s |

老实现第二行会是 50 笔 / 50 秒。第三行同时证明延迟开关是每请求读 Environment 的。

### 负向

预算检查挪回批末 → 单测两项红：

- `should_truncate_before_any_item_when_budget_already_spent`：期望 0，实际 2
- `should_truncate_mid_batch_when_channel_is_slow`：期望 1，实际 3

### 单测怎么测时间

不 sleep 一大段：`newRunner(1000L)` 配一个"每笔 1200ms"的 mock，第一条放行、处理完就超，
第二条被拦。全用例 1.2 秒。闸门卡在"处理一条的时间"上，而不是字节码层面的时间。

## 主动查单的公平性（scripts/verify-query-fairness.py，4 项）

### 问题形态

一轮能查多少 = 时间预算 ÷ 单笔渠道耗时。渠道 1 秒/笔、预算 20 秒时只有 20 笔。
窗口是 [now-30min, now-2min]，积压超过一轮的量时，"先查谁"就决定了谁会被跳过。

倒序（最新优先）每轮都从最新的 20 笔开始，这些单渠道说"没付"、状态不变，
下一轮还是它们。最老的那批永远轮不到，30 分钟一到滑出窗口，永久丢失。

正序（最老优先）被跳过的是最新的单，它们还在窗口里，下一轮还有机会。

### 游标规则

| 情形 | 游标 |
| --- | --- |
| 扫到底（不满一批）且无失败 | 清空，下一轮从头 |
| 满批且全部成功 | 推进到本批最后一条 |
| 某条抛异常 | 停在它之前，下一轮重试它 |
| 被预算掐断 | 推进到已成功的最后一条 |
| Redis 不可用 | 读不到 → 从头开始（降级） |

"只推进到连续成功的最后一条"和库存对账的水位规则一致：越过去等于永久丢掉那条。

### 验证

100 笔单、create_time 从 25 分钟前到 3.5 分钟前均匀分布、渠道 1 秒/笔、连跑三轮：

```
第 1 轮：覆盖 n=1~16
第 2 轮：覆盖 n=17~36
第 3 轮：覆盖 n=33~56
```

改之前（倒序）三轮都是 n=81~100，C/D 两项红。

### 可观测性

查单在渠道返回"没付"时不改任何状态，库里没有痕迹。`MockChannelQueryGateway`
记了每单被查次数，`GET /internal/mock-channel/query-counts` 读出来，
`POST /internal/mock-channel/query-counts/reset` 可以按轮清零——脚本靠它算"这一轮覆盖了哪些单"。

### 注意

60 秒一轮的定时任务和手动触发的接口共享同一个游标，两边都在推进。
所以脚本容忍"相邻两轮重叠 ≤5 笔"（实测 4 笔就是定时任务插进来查的），
真正的失败形态是"两轮几乎完全重合"。

## 僵尸单清理的公平性（scripts/verify-zombie-fairness.py，6 项）

### 问题形态

清理任务一轮的容量是 `max-batches × batch-size`（默认 500），而 `afterId` 每轮从 0 开始。
队头要是堆满"清不动"的单（订单还 PENDING_PAYMENT / 已 PAID / 查不到），每轮捞到的都是同一批，
后面的真僵尸永远清不到——不是慢，是原地踏步。

### 游标规则

| 情形 | 游标 |
| --- | --- |
| 每批处理完（关掉或跳过都算） | 推到最后一条 id |
| 不满一批 / 没有候选 / 末条 id 为 null | 清空，下一轮从头 |
| Redis 不可用或值解析失败 | 当成 0 |

"跳过也推进"是这里的核心：skip 不是失败，卡在它身上就是堵塞。而清空游标让"当时还在等付款、
现在已超时关单"的单能被回头清掉。

### 验证

用 `batchSize` 参数把一轮压到 2×5=10 条：

```
10 条堵路单（订单 PENDING_PAYMENT，id 小）  ← 吃满一轮容量
 3 条真僵尸（订单号不存在，id 大）
```

第 1 轮 `扫描=10 关闭=0`，第 2 轮 `扫描=3 关闭=3`，堵路单不动，游标扫到底后清空。

负向（`loadCursor()` 改 `return 0L`）→ D/F 两项红。

### 三个环境坑（写新脚本时会再碰到）

- **定时任务会抢跑**。造数若落在定时任务的窗口里（`min-age 60`），它会在两轮之间把可清理的单关掉。
  造数用当前时间 + 手动触发传 `minAgeMinutes=-1`，就绕开了。
- **真实下单造的数据删不掉**。订单号是订单服务生成的，带不上脚本前缀，`finally` 必须按 `paymentNo` 删，
  否则跑几次就积一堆老 WAIT_PAY，下次跑先扫到它们（表现为"第 1 轮就清到了东西"）。
- **不要假设库是干净的**。`minAgeMinutes=-1` 会扫到库里所有待支付单，CI 上前面步骤留下的那些
  会把一轮容量吃光。开跑前把它们 `create_time` 挪到 2 天后（备份表），结束时还原——
  本地干净、CI 有残留，这是最容易漏掉的一类差异。

## 僵尸清理候选查询的执行计划（scripts/verify-query-plan.py L / L2）

僵尸清理每批要捞 100 条"超时未付款"的支付单。原 SQL 按 `id asc` 排序，索引却是
`idx_status_create (status, create_time)`，排序键和索引顺序对不上，优化器只能二选一：

- 走 PRIMARY 按 id 正序扫，边扫边过滤——实测 `rows≈101046`；
- 走 `idx_status_create` 取全部候选再 filesort——实测 `Sort(18.5ms)`，`rows=499`。

哪个被选中取决于当次的选择性估算，两个都坏。改成 `(create_time, id)` 双列游标后：

```sql
WHERE status = 'WAIT_PAY' AND create_time < NOW() - INTERVAL 60 MINUTE
  AND (create_time > ? OR (create_time = ? AND id > ?))
ORDER BY create_time ASC, id ASC LIMIT 100
```

执行计划是 `Covering index range scan`，无 Sort，扫到 100 条就在 limit 处停下，0.12ms。

L 项断言两件事：**用了 `idx_status_create`** 且 **没有 filesort**。只判后者不够——走 PRIMARY
正序扫同样没有 filesort，但代价是扫穿全表。L2 断言取一批的绝对耗时 < 5ms，日志里同时打旧写法
耗时做对照（实测 1.151ms vs 17.063ms），但不拿倍数做断言：旧写法被优化器选中 PRIMARY 时
也能提前停，倍数完全取决于优化器当次的选择，断言倍数会在 CI 上随机红。

脚本里的 `ZOMBIE_QUERY` 是 `PaymentPersistService.findZombieCandidates` 的 SQL 副本，
两者必须一起改。只改代码不改脚本，脚本就在测一个已经不存在的东西——这是这类体检脚本
最容易失效的方式。

游标格式从 `id` 变成 `createTime|id`，所以改完后 `verify-zombie-cleanup.py`（10/10）和
`verify-zombie-fairness.py`（6/6）必须重跑，不能假设"只是改了排序键"。旧格式（纯数字）
在 `loadCursor()` 里 `indexOf('|') <= 0` 会打 warn 返回 null，从头开始扫，不会卡死。

## 订单回补候选查询的索引（scripts/verify-query-plan.py N1~N4）

库存回补重试捞的是"已关单但库存没回补"的订单：

```sql
WHERE deleted = 0 AND status = 'CANCELLED' AND stock_released = 0
  AND release_attempts < 3 ORDER BY id ASC LIMIT 50
```

这条查询的形状和前面几条不同：**条件命中率极低**（真实库里 CANCELLED 占八成多，其中
`stock_released=0` 的几乎为零），但**扫描范围没有上界**（只要 id 更大就算候选）。
两者相乘，就是每 60 秒扫穿一次整张订单表。20 万行实测 `Index scan on t_order using PRIMARY`，
扫 202729 行、129ms，返回 3 行。

索引 `idx_release_pending (status, stock_released, id)` 的设计：前两列是等值条件，直接定位到
`(CANCELLED, 0)` 这个前缀；第三列 id 提供 `order by id` 的顺序，扫到 limit 就停。
`release_attempts < 3` 是范围条件，放进索引对定位没有帮助，留在回表后过滤——候选只有几行，
过滤成本可以忽略。

N2 断言索引是三列（防止有人只加了 `(status, stock_released)` 就以为完事；那样还得按 id 排序，
照样 filesort）。N3 断言执行计划必须是 `Index lookup on idx_release_pending` 且无 filesort。
N4 断言取一批 < 5ms，日志里同时打出 `IGNORE INDEX` 的扫全表耗时做对照（实测 0.972ms vs 321.8ms）。

脚本里 `sql()` / `explain()` / `duration_seconds()` 原来都写死 `yichen_payment`，这轮加了
`schema` 参数。M 清理也跟着扩到 `t_order`——三个库都要 0 残留，否则下次跑先扫到一批历史数据，
断言"返回 3 行"就会莫名的红。

**存量库升级**要手工执行一次：

```sql
ALTER TABLE t_order ADD KEY idx_release_pending (status, stock_released, id);
```

`01-schema.sql` 只对新建库生效，CI 每次重建所以没事，线上不会自己长出来。

## 我的订单列表不做 N+1（scripts/verify-order-list-nplus1.py）

列表接口的明细原来逐单查，一页 25 单就是 25 条 `SELECT ... FROM t_order_item WHERE order_no = ?`。
这条 SQL 走 `idx_order_no`，单条零点几毫秒，**接口耗时上看不出来**——所以这个坑不能靠计时发现。

量法是数语句条数：`performance_schema.events_statements_summary_by_digest` 里所有
`DIGEST_TEXT LIKE '%t_order_item%'` 的 `COUNT_STAR` 求和，请求前后相减。比开 `general_log`
干净（不用改全局参数、不留日志表），比掐耗时可靠（25 × 0.3ms 和 0.3ms 在 30ms 的连接开销里
根本分不开）。

改后 `OrderPersistService.itemsByOrderNos` 一次 `IN (...)` 捞回整页，按订单号分组；
`myOrders` 用 `getOrDefault(orderNo, List.of())` 拼单——批量结果里没有某单时给空列表，
不能让整个列表 500（历史数据、逻辑删除、跨库不一致都可能缺）。

脚本断言的阈值是"增量 ≤ 3"而不是"必须等于 1"：`IN` 列表将来如果按长度分批，可能不止一条，
但不该随页大小线性增长。改前是 25，所以 3 这个阈值足以把 N+1 卡住，又不会因为实现细节微调假红。

造数要注意 id：脚本用的是 9.06e18 基准，比真实雪花 id 大，按 `id desc` 分页时这批一定在第一页；
如果哪天真实数据里出现了更大的 id，D 项"第一页全是造数单"会红——那是断言在提醒你换基准，
不是造数写错了。

## 库存回补毒单的人工出口（scripts/verify-stock-release-stuck.py）

`release_attempts >= 5` 之后任务不再捞这一单，注释说"留给人工"，但原来没有任何入口能查到它们。
这一步验证补上的出口是通的：清单能列、手动能跑、正常单被补、毒单不被误碰。

造数不用走下单接口：直接往 `t_order` 写 4 单——`OD-SR-1/2` 是 `CANCELLED + stock_released=0 +
attempts=1` 的正常待回补，`OD-SR-3/4` 是 `attempts=5` 的毒单。明细都指向 product 1001。
之所以能这么造：库存服务 `rollback` 遇到没有 DEDUCT 流水的商品会 `warn` 跳过并正常返回，
所以正常单会被标记成已回补（`stock_released=1`），不需要额外造库存流水和库存行——
否则脚本就得自己维护一份"库存可用量"的期望值，和回补这件事本身没关系。

8 项断言：

- A 造数：4 单 / 4 条明细；
- B `GET /internal/orders/stock-release/stuck?maxAttempts=5` 的结果里恰好是两条毒单，正常待回补的不混进来；
- C 同一接口传 `maxAttempts=6`，attempts=5 的单不出现——阈值是 `>=`，不是"大于"；
- D `POST /internal/orders/stock-release/retry?maxAttempts=5` 返回 `scanned >= 2` 且 `stuck >= 2`；
- E 重试后两条正常单 `stock_released=1`；
- F 两条毒单仍是 `stock_released=0`、`release_attempts=5`（没有被主任务顺手加一次）；
- G 再查一次清单，毒单还在（出口是持久的，不是一次性快照）；
- H 清理后 `OD-SR-` 前缀 0 残留。

脚本里 `MAX_ATTEMPTS = 5` 是硬编码的，**故意不读配置**：阈值如果被改小/改大，这里的断言会立刻红，
比读同一个配置源更能防"悄悄改坏"。

负向验证（做过）：把 `findStockReleaseStuck` 的 `ge` 改成 `gt`，重建 order 服务后跑，B/D/G 三项红、
5/8 通过。F 项仍然是绿的——毒单本来就没被碰，单看 F 抓不到这个回归，所以 B/D/G 三项才是护栏。

另外，定时任务那条路径单独确认过：手工留一条 attempts=5 的单，等一轮 60 秒，
order-service 日志出现 `WARN 库存回补有 1 单重试到顶（attempts >= 5）…清单：GET /internal/orders/stock-release/stuck`。

## 悬着的退款单能列清单（scripts/verify-refund-unsettled.py）

退款的两种"自己不会消失"的状态——`UNKNOWN`（渠道超时，钱不知道退没退）和 `FAILED`（重试到上限）——
原来在运维侧只有一个 `unknown/count` 数字，且不含 `FAILED`。这一步验证新清单接口。

造数直写 `t_refund` 3 笔，前缀 `RF-UN-`：

| 单号 | status | attempts | 用途 |
|---|---|---|---|
| RF-UN-1 | UNKNOWN | 1 | 应出现在清单，带 failReason |
| RF-UN-2 | FAILED | 3 | 应出现在清单（旧接口看不见的状态） |
| RF-UN-3 | REFUNDED | 1 | 不应出现 |

不造 `REQUIRED/REFUNDING`：那样 `retry/run` 会真调渠道、还得造支付单，跟"悬单能不能被看到"无关；
而且正因为没有可重试单，D 项才能验证"本批 0 笔也要报 stuck"这条早返回分支。

7 项断言：

- A 造数 3 笔；
- B `GET /internal/refunds/unsettled` 里恰好是 UNKNOWN + FAILED，REFUNDED 不出现；
- C 两笔都带 `failReason`；
- D `POST /internal/refunds/retry/run` 在无可重试单时 `scanned=0`、`stuck >= 2`；
- E `POST /internal/refunds/RF-UN-1/resolve?status=REFUNDED` 后，它从清单里消失；
- F `unknown/count` 与 `stuck` 各减 1，且 `stuck > unknown`（多出来的是旧接口看不见的 FAILED）；
- G 清理后 0 残留。

F 项用相对断言而不是"等于 0"：本地库里历史遗留了 6 笔 UNKNOWN 退款，绝对值断言必红。
CI 每次重建库不会有历史数据，但脚本要两边都能跑。

负向验证（做过）：把 `findUnsettled` 的 `in(UNKNOWN, FAILED)` 改成只 `eq(UNKNOWN)`，重建 payment 服务后
B/C/E 三项红、3/7 通过——清单里只剩 UNKNOWN，FAILED 果然无处可寻。恢复后 7/7。

**踩坑记录**：负向验证过程中宿主机 Docker 虚拟盘写满（59G 全部用尽），MySQL 对 `t_refund` 的 `DELETE`
报 `Lock wait timeout exceeded`，查 `information_schema.processlist` 又报
`The table '/tmp/#sql1_abe_0' is full`。真相是磁盘满，不是锁冲突。`docker builder prune -f`
回收 21.4G 构建缓存后一切恢复。以后见到"删表锁等待"先看一眼磁盘。

## 退款 FAILED 能被重开并走通（scripts/verify-refund-reopen.py）

上一轮验证了"悬单能列出来"，这一步验证"列出来之后能处理"：重开 `FAILED` → 自动重试再走一遍 → 真的退成功。

造数直写 `t_refund` 一笔：`RF-RO-1 / FAILED / attempts=3 / fail_reason='channel rejected'`、
`executing_until` 为 NULL（否则抢不到租约）。

8 项断言：

- A 造数状态正确；
- B 它出现在 `GET /internal/refunds/unsettled` 里；
- C 直接 `POST /{refundNo}/mock-refund` 被拒（409，消息含"转人工"）——先证明它是死单；
- D `POST /{refundNo}/reopen` 后库里 `REQUIRED / attempts=0 / fail_reason 为空`；
- E 再 `mock-refund` → `REFUNDED`；
- F 从悬单清单消失；
- G 对已 `REFUNDED` 的单再 `reopen` → 409，库里状态仍是 `REFUNDED`；
- H 清理。

E 项依赖 `MockRefundGateway` 默认成功——它有个 `yichen.refund.mock-fail-times` 开关（前 N 次失败），
脚本不碰这个开关；但那个计数器是进程级的，前面的脚本（退款超时/重试）会消耗失败次数。
因为本脚本不设开关，默认 `0`，无论计数到多少都直接成功，不受顺序影响。

G 项是这轮最关键的断言：`reopen` 的持久层条件是 `WHERE refund_no=? AND status='FAILED'`，
接口层还有一道 `if (!FAILED) throw`。**两道都要在**，负向验证时两条一起删、G 才会红（7/8，
`reopen(REFUNDED)` 返回 200 且库里被打回 `REQUIRED`）。只删一道另一道会兜住，测不出来。

## 库存回补毒单能被重开并补成功（scripts/verify-stock-release-reopen.py）

上一组（第六十五轮）验证了毒单"能列出来、能手动重试"，这一步验证"重试对它真的有用"：
手动 `retry` 只捞 `attempts < 5`，毒单永远轮不到，必须先 reopen 把次数归零。

造数直写 `t_order` 一笔 `OD-RR-1 / CANCELLED / stock_released=0 / release_attempts=5`
外加一条 `t_order_item`（`product_id=1001`）。不造 `t_inventory_log` 的 DEDUCT 流水——
`OrderStockReleaseService.rollback` 找不到对应流水时只 warn 跳过并正常返回，脚本因此不必假装库存。

8 项断言：

- A 造数状态正确；
- B 它出现在 `GET /internal/orders/stock-release/stuck?maxAttempts=5`；
- C 手动 `POST /stock-release/retry` 返回 `scanned=0 / released=0 / stuck=1`，库里 `attempts` 仍是 5
  ——先证明"有出口但清不动"；
- D `POST /stock-release/OD-RR-1/reopen` 后 `attempts=0`、状态仍是 `CANCELLED`、`released` 仍是 0；
- E 再 `retry` → `released=1`，库里 `stock_released=1`；
- F 从毒单清单消失；
- G 对已回补的单再 `reopen` → 409"该订单库存已回补，不需要重开"，库里 `released` 仍是 1；
- H 清理 `OD-RR-` 前缀的订单与明细。

C 项和 E 项是同一接口的前后对照，这是本脚本最值钱的地方：只断言 E 通过，看不出"没有 reopen 也能过"；
必须先用 C 证明原样跑不动。

G 项和退款侧第六十七轮同构：持久层条件是 `WHERE order_no=? AND status='CANCELLED' AND stock_released=0`，
接口层还有一道 `stockReleased == 1` 就抛。负向验证时两道一起删、G 才红（7/8，
`reopen(已回补)` 返回 200，库里那笔单被改成可重试——下一轮定时任务就会重复补库存）。
只删一道另一道会兜住，测不出来。

踩坑：这轮没踩新坑。沿用第六十六轮的两条：URL 里的中文参数要 `urllib.parse.quote`（G 项消息里有中文）；
脚本自清理前缀，跑完 `t_order` / `t_order_item` 不留 `OD-RR-` 残留。

## 库存回补不假装成功（scripts/verify-stock-release-quantity.py）

前四组验证的是"毒单能不能被看见、能不能重开"，这一组换到回补动作本身：它会不会在没补成功、
或者补错了数量的情况下，仍然把自己的账做成"已完成"。

两处来源：

- `InventoryService.rollback` 原来用调用方传来的 `quantity` 加库存，不看 DEDUCT 流水；
- `InventoryClientFallbackFactory.rollback` 原来在降级时返回 `Result.ok()`。

8 项断言（三条独立商品 1111 / 1112 / 1113，互不干扰）：

- A 造数：订单 `OD-QN-1` 明细 1111×5、1112×3，只给 1111 造 2 件的 DEDUCT 流水；
- B 基线：1111=100、1112=50；
- C 跑一轮回补，`scanned=1` 且订单 `stock_released=1`；
- D 1111 只加回 2 件（100 → 102），不是明细里的 5 件（105）；
- E 1112 一件没加（仍是 50）——没有扣减流水说明当时没扣过，不补才是对的；
- F 停掉库存服务，另造一单 `OD-QN-2`：回补 `failed=1`，订单 `stock_released=0`、`attempts>=1`；
- G 起回库存服务后重跑，`stock_released=1`；
- H 清理订单 / 流水 / 库存三条线，全部无残留。

D 项和 E 项是一对：D 防"多还"，E 防"凭空还"。只断言 D，把回补改成"流水有就按流水、没流水也按请求"
照样能过；只断言 E，"数量按流水"改成"数量按请求"照样能过。

F 项是这轮最关键的一条：它把 inventory 容器 `stop` 掉再发一次 retry。旧代码里 Feign 降级返回 ok，
订单侧立刻 `stock_released=1`，脚本会看到"服务都停了还说补成功"。断言不看 HTTP 200，只看库里的
`stock_released` 和 `attempts`——降级路径的"成功"没有意义，库里的状态才有。

G 项有一段防呆：每次失败都会累加 `release_attempts`，而 `attempts >= 5` 的单会被 retry 跳过（第六十五轮）。
所以循环里每轮失败后把测试单的 `attempts` 归零，避免脚本自己把单推成毒单，让后续断言变成"扫不到"
而不是"没补成"。

踩坑：

- 第二单必须放到 F 之前才造。一开始两单一起造，C 那轮 retry 会把 `OD-QN-2` 一并补掉（日志
  `skipped=1` 但照样 `markStockReleased`），到 F 时已经扫不到它，F 假红。
- 负向要两处一起改：只改数量、不改降级，只有 D 红；只改降级、不改数量，只有 F 红。
- `finally` 里 `return` 会吞掉异常并触发 `SyntaxWarning`，把 `return` 挪到 `try/finally` 之后。

## 明细缺失的单不会被当成已回补（scripts/verify-stock-release-missing-items.py）

第三种"假装成功"，比前两种更彻底：不是数量补错、也不是降级放行，而是**根本没有可补的东西**，
却把自己的账做成已完成。

造数很直接：往 `t_order` 插一笔 `OD-MI-1 / CANCELLED / stock_released=0 / release_attempts=0`，
不插 `t_order_item`。

6 项断言：

- A 造数正确且明细数为 0；
- B 跑一轮回补：`failed=1`、`stock_released=0`、`attempts=1`；
- C 再跑 4 轮：`attempts=5`，仍未标记回补；
- D 出现在毒单清单（`GET /internal/orders/stock-release/stuck?maxAttempts=5`）；
- E `reopen` 后 `attempts` 归零，再跑一轮又失败（`attempts=1`、`released=0`）；
- F 清理。

B 项是核心：旧实现这里返回 `released=1`，因为明细为空时直接 `markStockReleased`。
C 项证明"失败"不是一脚踩空——它会按正常节奏累积，最后进入人工可查的清单；
如果只改 B 不改累积逻辑（比如返回 false 但不计数），C 会停在 `attempts=1` 永远进不了清单。

E 项专门验证重开不会绕过这条判断：`reopen` 只把 `attempts` 归零（第六十八轮），
缺明细这件事没变，所以下一轮仍然失败。这和退款侧"重开只对 FAILED 有效"是同一个纪律：
重开是给"能救但被拦下的单"用的，不是给"根本没法处理"的单开绿灯。

负向验证：改回 `markStockReleased + return true`，B/C/D/E 一起红（2/6）——
订单直接变成已回补、清单里消失、reopen 被 409 拒。四项同时红说明这条链路的判断都压在同一个点上，
不存在"改回去还能靠别的断言兜住"。

踩坑：本地连续跑三个脚本（missing → reopen → quantity）时，前两个偶发 6/8。原因是
`docker compose up -d --force-recreate` 之后立刻跑，order 刚通过健康检查、Nacos 实例列表还没拉全，
第一次 Feign 调用失败。单独重跑即 8/8。

CI 第一次跑第 35 步（`verify-stock-release-quantity.py`）也红了一次，本地复跑 8/8。这一类
"停服务再起服务"的脚本对注册中心时序敏感，做了三处加固：

- `internal()` 捕获连接类异常（原来只捕 `HTTPError`，下游没起时脚本直接崩、看不到任何断言结果）；
- `stop` 之后 sleep 3 秒再 retry，避免容器刚停、Nacos 还没摘除时"停着却调成功"的假红；
- `start` 之后 wait_healthy 放宽到 240 秒，并先 sleep 5 秒再重试，重试轮次 8 → 10，
  每轮打印 `retry` 返回值与订单状态，失败时能直接从输出定位是"没补成"还是"没扫到"。

## 积压指标能抓、规则能加载（scripts/verify-backlog-metrics.py）

前面几组验证的都是"有入口能查"，这一组验证"不查也会被叫醒"：把毒单数、退款悬单数做成 Prometheus
指标，配上 `for` 时长的告警规则。

8 项断言：

- A 造 3 笔毒单（`attempts=5`，不在自动重试的候选里）；
- B order 的 `/actuator/prometheus` 里 `yichen_order_stock_release_stuck` 在刷新后变成 3；
- C 同期 `..._pending` 为 0——毒单不算"还能自动重试"，两个指标不能混；
- D `http://127.0.0.1:9090/api/v1/query` 读到同一个值（抓取链路通）；
- E `/api/v1/rules` 里 `YichenStockReleaseStuck` 与 `YichenRefundUnsettled` 都已加载且 `health=ok`；
- F payment 的 `yichen_payment_refund_unsettled` 与 Prometheus 里的值一致（本地历史 UNKNOWN 6 笔，
  所以只比"两边相等"，不比绝对值）；
- G 清理后指标回落到 0（只会涨的指标意味着天天误报）；
- H 数据清干净。

B 项要等两个周期：指标刷新 30 秒 + Prometheus scrape 15 秒，脚本用轮询而不是 sleep 固定值，
超时打日志（`stuck 超时，最后一次读到 X`），失败时能直接看出是"没暴露"还是"没刷新"。

E 项查的是 `health` 而不是"规则在不在"：规则文件写错（指标名拼错、表达式语法错）时 Prometheus
仍会列出这条规则，但 `health` 是 `err`，只看名字会漏掉。

负向验证：

- Gauge 改名 → B/D/G 红（5/8）：actuator 上找不到、Prometheus 查不到、清理后也"回落"不到 0；
- 规则 `for: 5m` 改 `for: 1s` → `docker exec -u 0 $PROM /bin/promtool test rules` 失败，
  因为 3m 的用例期望此时还没触发。

踩坑：

- promtool 要 `docker exec -u 0`：容器内进程是 nobody，`docker cp` 进去的文件是 root:root 600，
  不加 `-u 0` 会报 `permission denied`。
- 改完 `rules.yml` 宿主机文件不会自动生效（只读挂载，Prometheus 不自动 reload），
  本地验证要 `docker exec $PROM kill -HUP 1`；CI 是全栈新起，直接加载新文件。
- 规则里用 `max by (application)` 而不是裸指标：自定义 Gauge 带 `application/job/instance/env`，
  裸表达式会在每个实例上各报一条，`exp_labels` 也难写。

## 主动查单的公平性：脚本怎么独占游标（`scripts/verify-query-fairness.py`，7 项）

**这项验证的前提是"游标只由本轮推进"**。`yichen:payment:query:cursor` 是跨轮共享的，
payment 里 60 秒一轮的 `PaymentQueryJob` 也用同一个游标。脚本清完游标造好 100 笔单之后，
只要定时任务插一轮，老的那批就被它扫掉了，脚本三轮从中间开始——"最老的 20 笔必须被查到"随机红。
本地连跑两次就能看到"相邻重复 9 笔"（正常是 0 笔），CI 上则表现为整步失败。

### 门闩

```bash
# 暂停（内部等正在跑的那一轮收尾，最多 40 秒）
curl -s -X POST -H 'X-Internal-Key: yichen-internal-dev-key' \
  http://127.0.0.1:8205/internal/payments/query/job/pause
# {"code":200,"data":{"paused":true,"running":false,"skippedRounds":0}}
# 恢复
curl -s -X POST -H 'X-Internal-Key: yichen-internal-dev-key' \
  http://127.0.0.1:8205/internal/payments/query/job/resume
```

- `paused=true running=false` 才是真的静止；`running=true` 说明等超时了，还有一轮在跑。
- 门闩只挡定时任务，手工 `POST /internal/payments/query/run` 不受影响——运维要跑还是能跑。
- `skippedRounds` 是累计被挡住的轮次数，脚本靠它在 F 项证明"暂停真的拦到东西了"，
  而不是只看接口有没有返回 200。

### 七项

| 项 | 断言 | 红了的含义 |
| --- | --- | --- |
| A | `paused=true running=false` | 暂停没生效 / 等超时，后面三项不成立 |
| B | 造 100 笔（`PAY-QF-1..100`），时间从 25 分钟前铺到 3.5 分钟前 | 造数失败 |
| C | 三轮都跑完，且三轮内部都是"被预算掐断" | 渠道没调慢，或预算开关没生效 |
| D | 最老的 20 笔全部被覆盖 | 按 create_time 倒序（最新优先）实现，最老的单永远轮不到 |
| E | 每轮最老 n 比上一轮至少推进 5 | 正序但不带游标：每轮都从同一批开头 |
| F | 暂停期间 `skippedRounds` 至少 +1 | 门闩没拦住定时任务（负向验证就改这里） |
| G | 清理（清掉 100 笔，表里无残留） | 造数没清干净，会污染下一次 |

### 负向验证

把 `PaymentQueryJob.queryWaitingPayments()` 的第一行改成 `if (gate.isPaused() && false) {`（永远放行）：
重建 payment 后重跑 → `6 通过 / 1 失败`，红的是 F（等 150 秒被挡 0 轮）。同一次运行里 E 会显示
相邻重复 10 笔，把"定时任务插队"这件事直接摆在数字上。

### 踩坑记录

- 只是"清游标"不够：清完到第 1 轮开始之间有几十毫秒到几秒的空隙，定时任务正好落在里面就是红。
  必须让定时任务在这段时间里进不来。
- `pause()` 不能只置标志位：正在跑的那一轮用它已经拿到的游标，跑完还会写一次。要等 `running` 落回 false。
- `tryEnter()` 与 `pause()` 交错时以 `paused` 为准。反过来会出现"暂停已返回，但还有一轮在推进游标"。
- `fixedDelay` 的任务不要排队：`tryEnter()` 拿不到位就直接跳过。排队在慢渠道下会越积越多，
  积到后面全是过期轮次。
- F 项最坏要等两分钟（定时间隔 60 秒 + 一轮最多 20 秒 + 相位），CI 步骤给了 `timeout-minutes: 6`。
- 脚本失败时打印 `::error::`：CI 的 `/logs` 匿名 403，`check-runs/{id}/annotations` 是唯一能读到的
  失败细节（只有一句 "exit code 1" 时什么都判断不了）。

## 暂停能被看见：门闩指标与"忘恢复"告警（`scripts/verify-query-job-gate-metrics.py`，7 项）

主动查单的暂停是手工动作（`POST /internal/payments/query/job/pause`）。停摆是静默的：
不报错、不打 ERROR，只是没人再补查"渠道回调丢了"的单，订单停在 `PENDING_PAYMENT` 等超时关单。
所以 `paused` 要有指标、要有规则。

| 指标 | 类型 | 来源 | 说明 |
| --- | --- | --- | --- |
| `yichen_payment_query_job_paused` | Gauge 0/1 | `QueryJobGate.isPaused()` | 暂停中为 1 |
| `yichen_payment_query_job_skipped_rounds` | Gauge（累计） | `QueryJobGate.skippedRounds()` | 只在"该跑却没跑"时涨 |

两个 Gauge 都**直读内存**，没有 `@Scheduled` 刷新——值本来就在原子变量里。上一轮的积压指标要
定时刷新，是因为那得 COUNT 表；这里别照抄。

规则：`YichenQueryJobPaused`，`max by (application) (yichen_payment_query_job_paused) > 0`，`for: 10m`。
10 分钟是"一次验证脚本暂停几十秒到两三分钟"和"忘了恢复"的分界线。

### 七项与红了的含义

| 项 | 断言 | 红了的含义 |
| --- | --- | --- |
| A | 开跑前 `paused=false` | 别人把服务留在暂停里；脚本会先 resume 再继续 |
| B | pause 后 actuator `paused=1`，`skipped_rounds` 可读 | Gauge 没注册、或读错了字段 |
| C | Prometheus `max by (application)` 为 1 | 抓取链路断了 / 指标名对不上 |
| D | 规则 `health=ok` | 规则文件解析失败（表达式写错、label 名错） |
| E | 此刻没有 `firing` 的 `YichenQueryJobPaused` | `for` 没生效，一暂停就报——这种告警会被当噪音关掉 |
| F | resume 后 actuator 与 Prometheus 都回 0 | 指标只涨不落，恢复后看板还显示暂停中 |
| G | 收尾 `paused=false` | 脚本失败了没恢复，服务被留在暂停里 |

### 踩坑记录

- `/api/v1/alerts` **同时返回 pending 和 firing**。只按 `alertname` 过滤会把 pending 当成"已经告警"，
  E 项必红。要判 `state == "firing"`。
- 内部接口 `GET /internal/payments/query/job` 也要带 `X-Internal-Key`，不带是 401——脚本里
  普通 `get()` 没带 header，第一次跑就是这么挂的（A、G 两项红，B 以后根本没跑）。
- 指标恢复后要等一个抓取周期（`scrape_interval` 15s）才在 Prometheus 里回落，F 项用轮询而不是睡固定秒数。
- 负向验证改 Gauge 要重建镜像（约 2~3 分钟），比 promtool 那种 1 秒的负向贵得多；两处都做，
  是因为 promtool 只证明规则表达式对，证明不了"指标真的在变"。

## 停服务类的断言：怎么才算"真的停了"（`scripts/verify-stock-release-quantity.py`）

"下游挂了，我这边的行为要对"这类验证，最容易错的一步是**怎么确定下游真的挂了**。
`docker compose stop` 返回只代表信号发出去了：进程可能还在收尾、端口还能 accept、Nacos 还没摘除。

现在 F 段的做法：

```python
compose("stop", "inventory-service")
if not wait_container_down("inventory-service"):   # 容器非 running 且 /actuator/health 连不上
    bad("F 库存服务停干净", ...)                    # 明说是"没停干净"，不去撞运气
    return finish()
seed_down_order()                                  # 停干净之后才造数
retry_once()                                       # 这时 released=0 才是可信的
```

三个要点：

1. **两个条件都要满足**：容器状态 + 端口探活。只看 `docker inspect` 会漏掉"容器 exited 但
   宿主端口还被占着"；只看探活会漏掉"容器在 restarting、探活偶发成功"。
2. **先停干净再造数**。反过来写的话，中间那段窗口里单已经存在、服务却还活着，
   一旦 retry 撞进去就把单标记成已回补，后面再也没法验。
3. **等不到就判红并说明原因**，不要跳过、也不要继续往下做。CI 上最贵的是"红在一句
   exit code 1、不知道红在哪"。

### 踩坑记录

- `time.sleep(3)` 这种固定等待在本地够、在 CI 上不够（容器多、CPU 紧张）。凡是"等某个状态"
  都应该轮询状态本身，而不是睡固定秒数。
- 断言里带 `scanned == 1` 这种"全世界只有这一笔"的条件很脆：别的步骤留了数据就红，
  而且红得莫名其妙。断言要盯住自己造的那笔。
- 脚本要给 CI 留可读的失败细节：`print("::error::...")` 会变成 check-run 的 annotation，
  而 `actions/runs/{id}/logs` 匿名是 403。

## 暂停时长：0/1 之外的三个数（`scripts/verify-query-job-gate-metrics.py`，10 项）

| 指标 | 含义 | 用途 |
| --- | --- | --- |
| `yichen_payment_query_job_paused` | 0/1 | 有/没有暂停 |
| `yichen_payment_query_job_pause_seconds` | 本次已暂停秒数（未暂停 0） | 看板直接显示"停了 N 秒"；critical 规则按它分级 |
| `yichen_payment_query_job_last_pause_seconds` | 最近一次完整暂停时长 | 复盘："那次忘了恢复，停了 38 分钟" |
| `yichen_payment_query_job_pause_count` | 累计暂停次数 | 分辨"偶尔暂停"和"一直在被暂停" |

### 重复 pause 不重置起点

```java
if (!paused.getAndSet(true)) {   // 只有从"没暂停"翻到"暂停"才记起点、才 +1
    pauseCount.incrementAndGet();
    pauseStartedAt.set(System.currentTimeMillis());
}
```

脚本重跑、运维手滑点两下，都不该把"已经停了 47 分钟"清零——那正是最该留住的数字。
单测 `should_not_restart_timer_when_paused_twice` 钉住这一条。

### 两层告警

| 规则 | 表达式 | for | 级别 | 语义 |
| --- | --- | --- | --- | --- |
| `YichenQueryJobPaused` | `paused > 0` | 10m | warning | 停太久，大概不是"正在跑验证" |
| `YichenQueryJobPausedLong` | `pause_seconds > 3600` | 1m | critical | 停了 1 小时，人可能已经走了 |

第二个用 `pause_seconds` 而不是 `paused ... for 1h`：`for` 是"连续满足 1 小时"，中间只要恢复过一次就重新计时；
`pause_seconds` 是门闩自己记的**这一段**停了多久，语义一致但告警文本能带上具体秒数。

### 踩坑记录

- **`sed -i` 会换 inode，单文件 bind mount 会断**。`sed -i '' s/x/y/ deploy/prometheus/rules.yml` 之后，
  容器里 `/etc/prometheus/rules.yml` 变成 dangling：`docker exec cat` 报 No such file，
  Prometheus reload 报 `loading groups failed ... no such file or directory`，但 `ls` 还列得出文件名。
  现象是"SIGHUP 之后规则没更新"，很容易误判成 YAML 写错。改这类被单文件挂载的配置，用
  `python open(...,'w')` 或 `cp`（就地写，inode 不变），或者改完 `docker compose up -d --force-recreate prometheus`。
- 重建 prometheus 之后 `/tmp` 里的 `rules_test.yml` 也没了（容器重建 = 新文件系统），
  `promtool test rules` 前要重新 `docker cp`。
- 新规则刚加载时 `health` 是 `unknown`，要等一个 `evaluation_interval`（这里 30s~1m）才变 `ok`。
  脚本 D/J 项如果紧接着 reload 就跑，会读到 unknown——本地验证时等 40 秒再查。

## 性能类断言：别拿"单笔最慢"判死（`scripts/verify-mq-down.py`）

"Kafka 挂了不能拖慢下单"这条要验，但断言怎么写很关键。这里踩过两次：

### 踩坑 1：把冷启动当退化

停服后第一单要建连接、Feign/Nacos 缓存还冷，CI 上能到 3.6 秒。原来的断言是
"任何一单 > 1.5 秒就红"，于是整步判死在环境上。

现在：停服后先下一单预热（不计入），统计从第二单开始。

### 踩坑 2：把"设计好的等待"当退化

`max.block.ms: 500` 在 Kafka 不可达时对每单生效，实测 5 单稳定 567~578ms。
配置注释里写着"停服期间单笔最坏等待约 0.6 秒"——这是有意的取舍，不是 bug。

所以阈值放在 **p50 > 1000ms**：正常 0.57s 通过；真失控（比如 `max.block.ms` 被调成 60s）
时 p50 直接是 15 秒，一抓一个准。再加一条"≥2 单超 1.5 秒"兜住"少数几单被拖死"的形态。

### 附带的观察（未修）

负向把 `max.block.ms` 调成 60000 后：网关 15 秒超时返回 504，但 **order 仍在后台把单做完**，
库存照样扣了——5 单 504，库存少了 5。"用户看到失败、系统却成功了"是超时语义问题，
不是这一轮的范围，记在这里以免忘记。

### 通用写法

- 有 "warm-up" 的链路（新建连接、JIT、缓存冷）先跑一次不计入。
- 判"有没有退化"看中位数/分位数，判"个别请求被拖死"看超标单数，两者都要有条件。
- 统计口径变化时，所有基线都要跟着挪（比如加了预热单，库存基线就得在预热之后读）。

## 停容器类断言：先确认它真停了，再断言"降级"

`docker compose stop <svc>` 返回 0 只说明信号发出去了。容器可能还在 `running`、端口还通、
上游连接池里的老连接还好用。这时候去断言"Redis 挂了以后查询要降级"，测到的其实是
"Redis 好好的时候查询正常"——结果不是假绿就是假红，而且**假红会长成另一项的失败**：

- Redis 没停 → 库存查询走缓存 200、值与库一致 → 降级项通过；
- Redis 没停 → 下单正常 200 → fail-closed 项（期望 503）红。

日志上看到"下单 fail-closed 失败"，人会去查幂等和锁，方向完全错。

**范式**（`verify-redis-down.py` 的 `wait_redis_down`、`verify-stock-release-quantity.py` 的
`wait_container_down` 同一套）：

```python
def wait_redis_down(timeout=60):          # 双条件，缺一不可
    while not timeout:
        status = docker_inspect("State.Status")
        if status != "running" and redis_cli("PING") != "PONG":
            return True                    # 进程退了 + 端口不通
        sleep(2)
    return False
```

配套三条：

1. **等不到就判前置项红**，措辞写"没停干净，后面的断言不成立"，别让它伪装成业务断言失败；
2. **失败路径自己把环境恢复**（本例 `start` + 等 `PONG`），脚本不能留下一个停着的 Redis；
3. **`bad()` 带 `::error::`**。CI 日志匿名拉不到，annotation 是唯一能读到的失败细节。

同一个坑已经在 `verify-stock-release-quantity.py`（Feign 停服后三秒还通）、
`verify-redis-down.py`（Redis 停服后仍返回 200）上各踩过一次。凡是"停掉某个依赖，
断言上游要降级/拒绝"的脚本，都要走这个范式。

## 超时语义：用户看到失败、系统却成功

"网关超时"和"业务失败"是两件事。`response-timeout` 到点只是**网关不再等**，order 的线程
还在跑，该落库的照样落、该扣的库存照样扣。这类单在日志里长得像成功、在用户眼里是失败，
比明着报错更危险：用户重试就是重复下单。

判定一个链路有没有这个问题，看两点：

1. **主链路上有没有"会因为别的东西不可用而阻塞调用线程"的调用**。典型是
   `KafkaTemplate.send()`（`max.block.ms`）、无超时的 Feign、`synchronized` 里的远程调用。
   判断标准不是"异常吞了没有"，而是"**最坏情况下调用线程会停多久**"。
2. **各段超时加起来有没有上限**。每段都 3 秒的四段链路，最坏是 12 秒，而网关可能只有 15 秒 ——
   看起来安全，加一个 N+1 查询就过线。要有显式的总预算，且**预算小于网关超时**。

范式（`OrderEventDispatcher` + `OrderCreateBudget`）：

```java
long deadline = budget.start();                 // 进主流程记一次
for (var item : items) {
    budget.check(deadline, "查询商品 " + item.id());   // 每个远程调用前查剩余
    ...
}
```

三条配套要求：

1. **异步化"与本单成功无关"的旁路**（发事件、写审计），请求线程只入队，不入队也返回成功；
2. **中止点必须能收手**：扣库存之前中止无副作用，扣库存之后中止要回滚库存，否则从
   "看到失败却成功"变成"看到失败却锁货"；
3. **被中止的请求要留下可查证据**：计数指标 + 文案写明中止在哪一步，脚本才能断言
   "没有多出订单、库存没变"。

验证这类修复，光看"下单更快了"不算数，要**把病根复现出来**：本轮把 `max.block.ms` 调到
60000、停掉 Kafka 连下 5 单，修复后全部 200（92ms 量级），修复前是每单 15016ms + 504。

## 反向证据别钉日志句子：文案是实现的，语义才是契约

`verify-mq-down.py` 里有一条"反向证据"：停掉 Kafka 之后，必须在 order 的日志里看到发送失败的记录，
否则用例可能空转——Kafka 其实没停成，下单照样 200，脚本全绿但什么也没验。

这类断言很容易写成 `logs.count("事件发送失败") > 0`，然后被一次无心的重构打断：本轮把发送挪进
`OrderEventDispatcher`，异常改在投递线程里记，文案变成「下单事件投递失败」，断言立刻红——
而 Kafka 真的断了、事件真的发不出去、语义完全没变。

两条做法：

1. **同时认几种等价文案**，并在输出里打印命中次数，让人一眼看出命中的是哪一种；
2. 更关键的是**别把"日志里有这句话"当成唯一证据**。能拿到更硬的证据就用更硬的：
   本轮同时比对了 topic offset（停服期间不增长、恢复后 +1）和库存按成功单数扣减，
   日志只是第三重保险。

顺带一个数字变化值得记住：同一套断言，异步化之前停服期间 p50 是 582ms（每单都在
`max.block.ms: 500` 上等），异步化之后是 **74ms**。如果哪天这个数又回到几百毫秒，
说明有人把发送挪回了请求线程。

## "恢复现场"比"制造现场"更容易出错

改 Nacos 配置类的脚本，问题几乎都不出在"把值改坏"，而出在"改回来"：

- 恢复成 DELETE → 客户端不刷新，`Environment` 里留着坏值（本轮 CI 就红在这）；
- 恢复得太快就断言 → 配置推送有延迟，1 秒不够；
- 恢复的形态和原来不一样 → 后面步骤读到的是"另一份配置"。

三条做法：

1. **要的是变更事件，不是"文件不存在"**。哪怕原值本来就是空的，也发布一份内容（哪怕只有一行），
   让客户端收到一次 push；
2. **恢复后轮询到行为正确为止**（下单能 200、阈值是新值），而不是 sleep 固定秒数；
3. **恢复失败时把现场打出来**（当前 Nacos 内容），否则 annotation 上只有"503"，看不出是没恢复还是慢。

另外一条：这类脚本的"本地绿"没有说服力。本轮本地 Nacos 里恰好残留着一份配置，
恢复走 publish 所以一直绿；把它 `DELETE` 掉再跑，才精确复现 CI 的初始状态。
**验证前先把自己的初始状态改成和 CI 一样。**

## 断言要钉"结果"，不要钉"一瞬间"（`scripts/verify-order-outbox.py`，14 项）

outbox 的状态是两步走的：`PENDING → SENT`，中间由中继每 2 秒推一次。写这类脚本最容易踩的坑是
**断言一个只存在几十毫秒的中间态**：

最初 F 段写的是"reopen 之后这一行变成 PENDING 且 attempts=0"。实际跑起来永远是红的：

```
[FAIL] F 重开成功 — 库里 [('OD...014', 'SENT', 0), ('OD...015', 'SENT', 0)]
```

中继 2 秒一轮，`POST /events/reopen` 返回、脚本再查一次库（大约 1 秒），中间已经投完变 SENT 了。
断言的是"我读的那一刻它在 PENDING"，而这件事跟"重开有没有生效"其实无关。

**改法：钉住一个不会被下一步抹掉的结果。** `markSent` 只改 `status`，不动 `attempts`，
所以"最终 SENT 且 `attempts=0`"只有一种可能——重开确实把次数归零了，然后才投出去。
这个断言既不会跟中继赛跑，也比原来更强。

推广到一类问题：验证"某操作生效"时，优先找**操作留下的、后续步骤不会覆盖的痕迹**
（计数归零、字段被清、时间戳变了），而不是"读一眼当前状态对不对"。

## 基线要在动手之前读（同一个脚本的两次翻车）

E 段和 F 段各要证明一次"消息真的进了 Kafka，不只是改了状态"，用的是
`kafka-get-offsets.sh` 前后对比。两次都红在同一个地方：**基线读晚了**。

- E 段：先 `compose start kafka`、等 broker 可用，再读基线。可 broker 一可用，
  中继已经把它补投完了，后面对比是 `+0`；
- F 段：先 `POST /events/reopen`，再读基线。一样的问题，reopen 一提交中继就投了。

两次的表现一模一样：状态明明变成 SENT，offset 却是 `+0`，annotation 写着"没真发出去"——
**是断言在骗人，不是系统在骗人。**

现在的写法：

1. E 段的基线取在 `compose stop kafka` **之前**——Kafka 停着的时候 offset 是冻住的，天然稳定；
2. F 段的基线取在 `reopen` **之前**；
3. 期望值不是写死的 `+1`，而是"该发几条就涨几条"（`3 - 已 SENT 数`），这样自动补投和人工重开两条路都对得上。

## 重试预算是有边界的：脚本要接受两条路，别只认一条

outbox 的重试是 5 次、退避 2/4/8/16/32 秒，**总覆盖约 62 秒**。而本地 `compose start kafka`
到 producer 换完元数据常常超过 10 秒，脚本把停服 → 3 单 → 刷次数 → 起服走一遍，`attempts` 就顶了，
事件转 DEAD。

一开始把 E 段写成"恢复后 2 条必须自己变 SENT"，于是随机红：

```
[FAIL] E 恢复后自动补投 — 120 秒内没补完，库里 [('...011', 'DEAD', 5), ('...012', 'DEAD', 5)]
```

这不是被测逻辑有问题，是**断言只承认了一条合法路径**。改成：

- E 段只钉"3 条都出结果，不许有一条卡在 PENDING"（SENT 或 DEAD 都算出了结果），并打印各几条；
- DEAD 的那部分由 F 段的 reopen 兜住，最终仍然要求"3 条全 SENT、offset 按条数增长"。

这样短抖动（自动补投）和长故障（人工重开）都能通过，而"事件丢了"依然过不去——
这也是这类"最终一致 + 人工出口"系统的正确验法：**允许晚到，不允许不到。**

## 共享状态的断言要钉"自己那份"，别钉总数（`scripts/verify-mq-down.py`）

"下单 5 单，库存应该少 5 件"听起来是最自然的一致性断言，但它假设了**库存只有我在改**。
CI 上这条断言红过一次：`104 - 5 次成功 应为 99，实际 109`——五单都成功了，总库存却多了 5 件。

多出来的 5 件不是这五单的，是同一时间窗里 `OrderTimeoutCloseJob` 关掉早先的待支付订单、回补库存造成的。
集成 job 跑到第 45 步已经十几分钟，早先造的待支付单正好到点；本地短跑十几秒，永远碰不到。

**做法**：把"总量对不对"换成"我这单的痕迹对不对"——

```
select order_no, type, quantity from t_inventory_log where order_no in (本次这 5 单)
```

要求每单恰好 1 条 `DEDUCT`、0 条 `ROLLBACK`。总额只打印、不断言。
这条比原来更硬：原来看总数只能证明"净变化对"，现在能证明"这五单各自扣了、没被我回滚过"。

推广到所有"共享计数"场景：库存、销量、topic offset、连接数、表行数——
凡是后台任务也会动的量，断言都要收敛到"本次操作自己的痕迹"（订单号、事件 ID、流水行），
否则迟早有一条别的任务的补偿在 CI 上把你打成红的。

## 清理类任务先问一句：删的是行，还是标记（`scripts/verify-outbox-retention.py`）

"过期数据按保留期删掉"听起来没有歧义，但在这套代码里 `mapper.delete(wrapper)` **不是删除**：
实体基类 `BaseEntity` 上有 `@TableLogic`，MyBatis-Plus 会把 `DELETE` 改写成
`UPDATE ... SET deleted = 1`。行还在表里，业务查询过滤掉看不见，可备份、迁移、DDL 一个都躲不过。
清理任务的目的恰恰是"让表别无限长"，用逻辑删除等于没做。

所以验证脚本的 B 项不是"接口返回 3"，而是"这 3 行**查不到了**"：
`SELECT biz_key ... WHERE biz_key IN (...)`，删掉的行不出现在结果里。接口返回值和指标只是附带口径。

**只钉"删掉了该删的"还不够，更要钉"没删不该删的"。** 同一张表里还有两种行不能碰：

- `PENDING`：还没投出去，删掉就是事件真丢（商品销量少算，只能靠对账猜）；
- `DEAD`：重试用尽等人工重开（`/events/reopen`），删掉等于把人工出口也堵了。

脚本各造一条 8 天前的 PENDING / DEAD（PENDING 的 `next_retry_time` 推到一年后，否则中继会把它
投出去、变成 SENT，用例自己失效），断言它们都还在、且 PENDING 仍是 `attempts=0`。
负向就是把 PENDING 先删掉，C/D/G 三项立刻红。

两个小坑顺手记下：

1. 保留期从 `Environment` 读 `Duration` 时别用 `getProperty(name, Duration.class, 默认值)`——
   单测里的 `MockEnvironment` 没有 Boot 注册的转换器，直接抛 `ConverterNotFoundException`。
   用 `DurationStyle.detectAndParse`，再自己兜底零值/负值/解析失败。
2. 查 Prometheus 的标签是 `application`（不是 `app`），写错不报错、只返回空；
   而且它是拉模型，改完要等一次抓取。脚本里对这类"外部异步确认"一律写轮询，不写固定 sleep。

## 接口 200 不等于"消息发出去了"（`scripts/verify-mq-down.py`）

把发送挪进 outbox 之后，"下单成功"和"事件进了 Kafka"中间隔着一个后台中继。脚本如果
在响应之后紧接着读一次 offset，读到的必然是旧值——CI 上就这么红了：`恢复后 offset 没增长：355 -> 355`。

两条通用做法：

1. **等结果，不等固定 sleep**：`wait_offset_at_least(target, 45)` 轮询到真涨为止；
2. **兜底路径也要写进脚本**：中继重试预算 62 秒封顶，broker 重启常常超过它 →
   事件转 DEAD。脚本要么承认这个边界并调用 `reopen`，要么就会把"设计内行为"报成"事件丢了"。

最后一样是"钉自己那份"：offset 只能证明**至少一条**发出去了，要证明"一条不丢"，
得按这 5 个订单号去查 outbox 的 `status`，要求 `{'SENT': 5}`。

## 框架的默认值也是设计决策（`scripts/verify-scheduler-isolation.py`）

`@EnableScheduling` 看起来是"开个定时任务"，实际还默认了**一条线程**。七个任务共用一条，
平时每个都是毫秒级，看不出来；等某个任务开始等网络（中继 × `max.block.ms` 500ms × 100 条），
其它任务就一起饿死。这类问题的特点是**只在故障时才显形**，所以验证必须制造故障。

怎么证明"两个任务真的在并发"，而不是"看起来配了 4 条线程"：

1. 接口上报**实测**的池状态（`/internal/orders/scheduler`），不信配置文件；
2. 采样 `activeCount` 的峰值——单线程时上限恒为 1，这个断言不可能假绿；
3. 日志里的线程名去重，作为旁证。

负向不需要改代码：`SCHEDULING_POOL_SIZE=1` 重建一次容器即可。结果很直接——
`91s 内只关了 0/50 单`，而正向同样的 50 单 34 秒就关完了。

一句话：**配置类缺陷的验证要落在"故障下的行为"，不是"配置项的值"。**


## 任务"没跑"和"跑空了"长得一样（`scripts/verify-reconcile-schedule.py`）

第七十九轮发现 inventory 的对账任务从没执行过。真正让人后怕的不是漏了 `@EnableScheduling`，
而是**没有任何东西会告诉你**：原来的日志只在补到东西时才打，所以

- 任务在跑、库里干净 → 日志安静；
- 任务根本没跑 → 日志同样安静。

两种状态在监控上完全重合，等于这个任务的存在与否不可观测。

### 让"在跑"变成一个能查的事实

三处证据，缺一不可，因为它们各自能被不同的方式骗过：

1. **内核线程名**（`/proc/1/task/*/comm`）：`@EnableScheduling` 生效才会创建调度线程池。
   注意 Linux 的 `comm` 只有 15 字符，`sched-inventory-1` 会截断成 `sched-inventory`，
   断言用前缀而不是全名。`/actuator/threaddump` 在 inventory 没暴露，这条是唯一直接证据；
2. **`runs_total` 计数器**：每轮无条件 +1，空轮也算。这是"任务与活干多少无关地存在着"的
   机器可读形式；而且它是**拉模型**，脚本要轮询等一次抓取；
3. **Redis 里的水位键**：证明这一轮真的扫了流水并往前推了游标，不是空转。

最后对一次账：日志轮数 ≈ `runs_total`。计数器涨了而日志没有，说明有人绕过日志路径加了
计数——比没有计数器更危险。

### 负向怎么造

把 `@EnableScheduling` 删掉重建 inventory 即可。A 项（线程名）与 B 项（`runs_total` 不存在）
会立刻红——**这正是修复前那个容器的真实状态**，所以这个负向不是构造出来的，是回归验证。


## 新加一个"会写数据"的后台任务，就是给所有测试加了一个并发写者

第七十九轮让库存对账真正跑起来（此前缺 `@EnableScheduling`，从没执行过）。它一上线，
CI 第 34 步 `库存回补毒单能被重开并补成功` 就红了——1 秒、退出码 1、看不出哪一项。

这条步骤测的是"毒单重开后能被补成功"，看起来和对账毫无关系。但两者都写库存：脚本断言
`available` 的精确差值，对账在后台把积压的孤儿流水回补成库存。**差值断言遇上并发写者，
就变成了掷骰子**。

处理原则：

1. **先把失败变可读**：断言失败必须 `print("::error::...")`，否则 CI 只给你一个退出码。
   这不是格式问题——没有它，这次的根因到现在还只能是猜测；
2. **再管住新写者的时机**：`RECONCILE_INITIAL_DELAY=20m`，让它在所有"库存精确差值"类断言
   跑完之后才启动；对应的校验步骤也挪到最后，不然等它等到超时也是白等；
3. **别用空串当默认值**：`${RECONCILE_INITIAL_DELAY:-60s}` 而不是 `${RECONCILE_INITIAL_DELAY:-}`，
   空串会把 yml 里的默认值覆盖成 `""`，`Duration` 解析直接启动失败（第七十八轮踩过）。

一句话：**测试环境里的"后台行为"，其启动时机要和断言分组对齐**，不能当成部署参数随便给。


## 日志是跨进程的，指标是单进程的——别把两种口径的数字直接比

对账校验脚本里有一条"日志轮数 ≈ `runs_total`"，本意是防"计数器涨了但任务没干活"。
它在 CI 上红了：`日志 5 轮，指标 1.0`。

两个数都没错：

- `docker logs` 累积**所有历史进程**的 stdout，进程重启几次就多几段；
- Micrometer 的 Counter 只活在**当前进程**，重启即归零。

直接比就是拿"容器生命周期"对"进程生命周期"。修法是先把口径对齐：

1. 按日志里最后一次 `Started InventoryServiceApplication` 切段，只数当前进程那一段；
2. 顺手把"启动段数"和 `RestartCount` 打印出来——它们本身就是信号：段数 > 1 说明这个服务
   在跑测试期间重启过，那比断言红更值得追。

还有一条方法论：这个红**可以在本地 10 秒内复现**（`docker restart` 一次服务即可），
不必等 25 分钟一轮的 CI。凡断言涉及"跨进程累积的东西"，先问一句"它是对齐哪个生命周期的"。


## "容器在跑"也需要一条断言（`scripts/verify-container-health.py`）

这套验证有 50 多个脚本，覆盖限流、幂等、超卖、退避、对账……但没有一条在管
**"这些东西还在不在"**。本地 `zipkin` 退出五个小时，全部脚本照旧绿。

体检脚本的四条断言，分别对应四种"看起来没事"：

| 断言 | 抓的是什么 |
| --- | --- |
| 全部 running | 进程没了，能力也就没了 |
| healthcheck 全 healthy | 进程在，但连不上数据库 / 端口没监听 |
| `OOMKilled=false` | 被内核杀掉，退出码往往只是 137，看不出原因 |
| `RestartCount=0` | 反复崩溃重启，日志里全是正常输出，只是被截成了几段 |

还有两条只打印不判负的：内存占用占比（`mem_limit` 是硬上限，贴顶就是下一次 OOM）、
启动段数（`>1` 说明被重启或停过）。

**为什么要区分"停过"和"死了"**：上一轮我把 `verify-degrade.py` 主动 `stop` 造成的多段日志
误判成 OOM 重启，差点去改内存上限。`RestartCount` 只统计**自动重启**，手动 `stop/start`
不算——这个区别就是判据本身。

**负向不需要造**：本地那个真坏掉的 zipkin 就是负向样本，A 项直接点名容器和退出时间。

### 它第一次跑就抓到了一个

CI 第 51 步红：`yichen-cloud-zipkin-1(Exited (3) 2 minutes ago)`。zipkin 是 compose 里唯一没设
`mem_limit` 的服务，无 cgroup 限制时 JVM 按宿主机 1/4 算堆，二十多分钟后被内核挑走。
链路追踪测试在第 10 步，那时它还活着——**时间差**让这个故障对所有功能测试隐形。

修法是给上限（`mem_limit: 384m` + `-Xmx256m` + `-XX:+ExitOnOutOfMemoryError`）：
资源要有边界，真撞上就痛快退出，让体检抓到，别半死不活地拖着。


## 内存上限是设计参数，不是随手写的数字

`mem_limit` 定了"这个容器最多能吃多少"，撞上就是 `Exited (137)` + `OOMKilled=true`，
退出码本身不告诉你任何原因。第八十一轮把整套上限重排了一遍，依据是三条：

1. **先看总量够不够**：上限合计 6.5G、宿主 15.6G——总量不缺，所以问题在"每一份"；
2. **按峰值定，不按感觉定**：采一分钟峰值，取值 × 1.3 作为上限。峰值的 1.0 倍等于没有余量
   （nacos 758/768 就是这么来的）；
3. **没有上限的容器最危险**：无 cgroup 限制时 JVM 按宿主机内存算堆（runner 上就是 1.7G），
   内存一紧张，内核先挑它。zipkin、prometheus、grafana、alertmanager 都属于这一类。

还有一个容易骗过人的现象：**`-Xmx` 不是预留**。把 `-Xmx1g` 放进 `mem_limit: 288m` 的容器，
它照样起得来，占用爬到 98% 也不会死，然后在某个高峰被内核杀掉。所以"配置不一致"不会在启动时
暴露，只会变成一次无法复现的 137——体检里的内存水位（≥90% 告警）就是为了在它发生前看见。

负向不用猜：把这个进程的上限压到低于工作集（alertmanager 从 128m → 8m），
立刻得到 `OOMKilled=true`、`Exited (137)`，体检的 A/C 两条同时红。

## 配错了不会报警，只会"看起来没生效"或"根本起不来"

这一轮给堆大小做参数化时，连着踩了两种完全不同、但都不显眼的失败：

**一种是安静的**：给 zipkin 写 `-Dzipkin.storage.in-memory.max-spans=50000`，语法没问题、
启动没有警告、服务照常收 span，唯一异常是"上限好像不存在"——灌 322 个 span 后旧 trace 一个没少。
去镜像里看 `BOOT-INF/classes/zipkin-server-shared.yml` 才知道真名是 `zipkin.storage.mem.max-spans`
（多写了一层 `in-memory`）。**Spring 的属性绑定对未知键不报错**，这类错只能靠"改一个极端值看行为变不变"
来验：把上限设成 10，先灌 trace A 能查到，再灌 20 个后 A 变 404，才算证明它生效。

**一种是响亮的但信息很少的**：`-Xms512m` 配 `-Xmx384m`，容器 `exited (1)`，日志几十行脚本回显之后
只有一句 `Initial heap size set to a larger value than the maximum heap size`。
只看 `Exited (1)` 会以为镜像坏了。所以体检加了第 5 项：从容器**声明的环境变量**里
（不是运行中进程，写反时根本没有进程）取 `-Xms/-Xmx` 比较，红的时候直接把
`-Xms512m > -Xmx384m` 打出来。

两条经验：

1. **任何"上限/阈值"类配置，都要用一个极端值证明它会变**。默认值下"看起来对"不算验证。
2. **配置写反时优先信任声明值**。进程参数只能证明"现在跑的"，声明值才能解释"为什么没跑起来"。

另外，这一轮的降堆实测顺带确认了功能不受影响：小堆（256m）下 `smoke.py` 26/26、
`verify-close-throughput.py` 3/3（200 单 27 秒）、`verify-oversell.py` 5/5、
`verify-order-list-nplus1.py` 5/5、`verify-trace.py` 8/8。

## "0 秒通过"是最好的破绽

一条校验如果瞬间通过，先别庆祝，先问它到底比了什么。第八十二轮 CI 里
「对账定时任务在跑」这步 0 秒成功，查下来是断言写成了 `runs_total >= 1`——
栈跑了半小时，计数早就几十，进门就满足。它证明的是"过去跑过"，而这一类任务
真正会坏的方式恰恰是"现在不跑了"（第七十九轮就是 `@EnableScheduling` 缺失，
任务从头到尾一次没执行）。

改法是把断言从"存在性"换成"增长性"：进脚本记下基线，**窗口内必须再涨一次**。
这里有两个必须一起想清楚的点：

1. **窗口必须盖住一个完整周期**。窗口比间隔短，就变成必然误报——最初把上限拍在
   300 秒，而本地默认间隔是 600 秒，等于把"配置默认值"变成了"必然失败"；
2. **窗口又不能随便拉长**，所以间隔要能下发：CI 用 `RECONCILE_INTERVAL=120s`，
   窗口 180 秒；本地留 600 秒，窗口 660 秒。脚本从容器里读这个值，两边同一套逻辑。

负向验证的构造方式也值得记一笔：要让"任务停摆但容器看着正常"，改
`RECONCILE_INITIAL_DELAY` 和 `RECONCILE_INTERVAL` 都设成 3600 秒再重建——
容器 healthy、`sched-*` 线程在、`/actuator/prometheus` 能读，只有计数不动。
这种状态下"看着一切正常"的脚本会绿，只认增长的脚本会红。

下次再写定时任务类校验，先问自己：**我这条断言在"任务已经停止"时会红吗？**

## 一条端到端断言，不如五条分段断言

告警链路（Prometheus 评估 → Alertmanager 分组 → webhook 投递 → 解除）本来只有一个
"通不通"的空洞。补的时候没有写成一条大断言，而是拆成基线 / 收到 firing / AM 里也有 /
收到 resolved / 内容完整五条。理由在负向验证里体现得很清楚：把 receiver 端口改错之后，
**A 和 C 仍然是绿的**——这条信息直接告诉你"规则命中了、AM 也收到了，断在最后一段投递上"。
如果只写"端到端通不通"，得到的只有一个红叉。

另一个反复出现的坑：**抽查不能取"第一条"**。第一版 E 项拿接收端文件里的第一条告警校验 label，
而本地同时有另一条 `YichenRefundUnsettled` 在 firing，它先被投递、label 里没有 `instance`，
于是 E 红。真正要验的是"我造的那条告警的 label 齐不齐"，所以必须先按 `alertname` 过滤。

还有一点值得记：`promtool test rules` 是**单元测试**，它证明的是表达式算得对；
`alerting` 段配错、receiver 地址不通、容器解析不到宿主，它一概不管。验证"配置真的被用上了"
只能靠制造一次真实通知，和第八十二轮那个"属性名写错不报错"是同一类问题。

## 断言之前先问：这个"事实"是谁的

退款自动查单这次踩了四个坑，全是"我以为的事实"和"实际的事实"不是一回事，而且都不在业务逻辑里。

**1. 基线不能取指标。** 服务刚重启时 `RefundBacklogMetrics` 还没刷过第一轮，gauge 的初值是
**0**，而库里明明有 6 笔 `UNKNOWN`。如果基线取 gauge，后面每一步都会算错；更糟的是它会
"看起来很合理"——0 也不像错的。改法：**基线取库（事实），再等指标追上它**。这一等反而
白捡一条断言："指标与库一致"。

**2. 定性为 FAILED 不会让悬单数下降。** `UNKNOWN` 和 `FAILED` 都算悬单：前者是"不知道钱退没退"，
后者是"确定没退、要人重开"。所以一轮查单跑完，只有"真退成了"那一笔会让 gauge 少 1。
第一版断言写的是"回落两位"，是错的——它不是代码错，是我对业务的误解。

**3. `docker exec` 里的 mysql 客户端默认 latin1。** 用 CLI 插入的中文读回来是问号，
**应用通过 JDBC 写的中文读回来也是问号**（因为读的时候连接是 latin1）。表现是
`自动查单：渠道确认退款成功` 变成 13 个 `?`，断言 `"自动查单" in fail_reason` 恒假。
要加 `--default-character-set=utf8mb4`。同一个坑还有一半：`mysql -N -B` 的列用 tab 分隔，
最后几列是空值时，`.strip()` 会把行尾的 tab 一起吃掉，`SELECT a, b, c` 变成两列。
空值一律用 `'-'` 占位，别用空串。

**4. Prometheus 15 秒才抓一次。** 跑完立刻查计数器，读到的是**上一轮**的值——不是"没涨"，
是"还没被抓"。计数器断言必须像等 gauge 一样轮询，否则会在 CI 上偶发红一条本来没问题的断言。

这四条合起来是一句话：**写断言时，"我要证明的事实"必须来自最靠近事实的那一层。**
库比指标近，指标比"我刚跑完"近；渠道账本比我们的推理近。

顺带记一个业务侧的判断，以后遇到同类问题不用重新想：渠道查单只会给两种确定答案
（退成了、退失败了）。**"查不到"和"金额不一致"都不是答案**——前者可能是还没落库，
后者说明渠道记的不是这张单。凭这两者改状态，第一次是猜对，第二次就是重复退款。
付款侧 `PaymentQueryRunner` 早就是这个原则（渠道说没付就什么都不做），退款侧照抄即可。

## 断言 `promtool` 绿了之前，先问：它校验的是"算式"还是"这条规则"

`promtool test rules` 是唯一能在 CI 里跑告警规则的单元测试。它的输入是**你手写的序列**，
输出是"这些序列喂给这个表达式，应该出这几条告警"。所以它证明的是**表达式算法正确**，
完全证明不了**这些序列在线上真的存在**。

第八十六轮就撞上了这件事：`YichenRefundQueryStalled` 写成
`increase(yichen_payment_refund_query_runs_total[30m])`，而服务根本没有这个指标名
（`runs` 是 `yichen_payment_refund_query_total` 上的一个 `result` 取值）。
`promtool` 全绿——因为我顺手把输入序列也写成了那个虚构名字：**测试和被测量的东西一起错**，
错法还对齐了。这种规则的失败方式是永远不响，而"永远不响"在监控里和"没有问题"长得一样。

补的检查不看表达式，只比名字：

    rules.yml 里出现的所有 yichen_* 名字  ⊂  /api/v1/label/__name__/values

一行正则 + 一次 HTTP 就能做，代价几乎为零，抓的正是"规则指向一个不存在的指标"。
凡是新加规则，这条检查会自动覆盖——它不认规则名，只认文件里出现的指标名。

顺带三条同类的坑，都是"绿了但没验到"的变体：

1. **`for:` 的时点要按"什么时候开始 pending"算，不是按"什么时候有数据"。**
   `for: 1m` + 第 1 分钟出现增量，第 2 分钟就已经 firing 了；想验"还没报"得放在 1m。
2. **`increase()` 会外推，写死的数字基本都会错。** 一分钟涨 1 笔、窗口 15 分钟，
   期望值不是 3 也不是 4，是 `increase` 把数据点外推到窗口边界的那个值。
   要么用 promtool 跑一遍把 `got` 拷回来，要么注解里干脆不写具体数字。
3. **序列必须盖住 `eval_time`。** `lookback` 是 5 分钟，序列在 45m 结束、50m 取值，
   正好落在边界上会被判成 stale，`got: nil`——报错看起来像"规则没触发"，其实是"没数据"。

还有一条更隐蔽的：**"告警在 firing"不等于"这一次触发的"**。`increase(...[15m])` 的意思是
一次触发会在窗口里留下 15 分钟的痕迹，于是"跑一次验收脚本 → 看到告警在 firing → 通过"
可以是上一轮留下的状态。两种复位方式都试过，都不行：

- 只重启服务：计数器归零，但 `increase` 把"从 4 掉到 0 再涨到 1"算成一次重置加一次增量；
- 只重启 Prometheus：更糟，新 TSDB 的第一条样本就是 4，`increase` 直接把它当成增量。

真正干净的做法是**两边一起从头开始**：重启服务（计数器 0）+ 重启 Prometheus（TSDB 空）。
`TSDB` 没挂卷，重启即清空。而且确认必须认 `startTime`（`/api/v1/status/runtimeinfo`），
不能只看 `/-/ready`——旧进程还没退干净时它照样回 200，读到的是旧数据。
最后一次验证的痕迹就留在 `scripts/verify-refund-query-alerts.py` 的 0 步里。

## 响不响，和「该不该响」是两件事

`promtool test rules` 能证明一条表达式在给定输入下算得对。它证明不了两件事，
这两件事本轮各踩了一次：

**一、喂进去的序列在线上到底存不存在。** 上一轮 `YichenRefundQueryStalled` 写成
`increase(yichen_payment_refund_query_runs_total[30m])`，这个名字根本不存在
（`runs` 是 `yichen_payment_refund_query_total` 上的一个 `result` 取值），
`promtool` 照样全绿——它只校验算术。

**二、规则的名字覆盖了哪些情况。** 本轮的 `YichenOrderEventOutboxDead`：
表达式是 `dead > 0`，名字是「有发不出去的订单事件」。听起来涵盖了「事件发不出去」，
实际上只涵盖「中继在跑、重试用尽」这一种。中继不跑的时候 DEAD 不涨，规则沉默。
这类问题 `promtool` 一个字都测不出来，因为表达式本身没错——**错的是它被当成了什么**。

### 怎么查这类问题

把规则里的名字当断言读一遍：「`X > 0` 持续 5 分钟」是否真的等价于「名字说的那件事发生了」？
问三个问题：

1. 让这个数涨起来，需要哪几个组件同时正常工作？
2. 如果其中一个组件停了，这个数还会涨吗？（会→规则是瞎的；不会→规则有效）
3. 那些组件停了的时候，有没有另一个数会变？

`dead` 的答案：需要中继跑 + 投递失败 + 重试用尽三者齐全；中继停了这个数不涨；
`pending` 会在中继停摆时涨。所以正确的做法是补一条 `pending` 规则，**而不是**去改 `dead` 的阈值。

### 写法上的两条规矩

**反误报和正命中必须成对写。** 只有「第 16 分钟响了」不够——还得有一条「正常抖动不响」，
否则把 `for: 15m` 误写成 `for: 1m` 也全绿。

**「涨得对」和「能回落」是两回事，分开断言。** 本轮负向验证里暴露得很清楚：
把 `countInflight()` 写成悬单条件后，`K`（涨到 2）红了，`L`（回落到基线）却是绿的——
坏版本一直停在基线，「能回落」永远为真。只有 `K` 承担了语义判断。

### 指标之间必须证明不重叠

补一个「另一半」的指标时，最容易犯的错是照抄已有的条件。所以 `K` 除了断言
`inflight` 涨到 2，还断言同一时刻 `unsettled` 一点没动。少了这一条，
把 `countInflight()` 写成 `UNKNOWN + FAILED` 也能过。

## 靠邻居活着的脚本，换个顺序就会红

「库存对账的定时任务真的在跑」这个脚本，在单 job 的 CI 里绿了十几轮；
第八十八轮把集成验证拆成两个并行 job，它第一次红：

```
D 对账水位已推进 — Redis 里 yichen:inventory:reconcile:cursor=None：一轮都没扫到流水
```

原因：`findOrphanDeductCandidates` 要「DEDUCT + 创建满 5 分钟 + id 大于水位」的候选，
扫不到就直接 `break`，水位不写。旧 job 里它排在「库存对账」后面，那位邻居造过流水；
新 job 是独立栈，前面没人造——于是它红，而红的原因跟"定时任务在不在跑"毫无关系。

判据很简单：**把脚本单独跑一遍还能过吗？** 不能，就说明它在偷别人的数据。

### 修的时候要小心"造数据的号"

给它补造数时踩了两次：

1. 号写死成 `9.15e18`（"看起来很大"）——本地 D 绿了，但**绿在别处**：
   候选条件是 `id > cursor`，本地 cursor 已被真实流水推到 2.13e18，
   我这条流水永远不会被扫到；D 当时判的是 `cursor > 0`，水位本来有值就过。这是假绿。
2. 那就写死一个接近 BIGINT 上限的号？那会把水位顶死：之后所有真实流水都落在水位下面，
   对账从此再不处理任何东西——用更隐蔽的坏换掉一个假绿。

正解是**紧贴当前水位 +1**（`max(cursor, MAX(id)) + 1`），并且把断言从"水位有值"收紧成
"水位 ≥ 我这条探针的 id"。前者保证会被扫到、不影响后续真实流水；后者保证绿的原因只能是探针。

教训可以带走：**造数的 id 必须相对水位数，不能相对"看起来够大"数**；
**断言必须指向自己造的那条数据**，否则它随时可以绿在别人的数据上。

## 429 有状态码，但没有身份

`http_server_requests_seconds_count{status="429", uri="UNKNOWN"}` 这条序列看着"数据齐全"，
其实 `uri` 是 `UNKNOWN`——429 由 Sentinel 的 SCG fallback 在路由模板落地前写回，
观测拿不到路径模板。于是告警只能喊"网关在被限流"，说不出是撞库还是阈值太紧。

修法是让 fallback 自己报身份（`CountingBlockRequestHandler` + `yichen_gateway_rate_limited_total{route}`），
本节只记测试侧的三件事。

### 只声明 bean 是假修

`SentinelSCGAutoConfiguration` 用 `ObjectProvider<BlockRequestHandler>` 取兜底处理器，
看起来"声明 bean 就行"。但它的 `init()` 是两步：

```java
blockRequestHandlerOptional.ifPresent(GatewayCallbackManager::setBlockHandler);  // 收编你的
initFallback();   // mode=response 且 response-body 非空 → 再 setBlockHandler 一次，覆盖掉
```

所以 bean 被静默覆盖后，**限流照样工作、429 照样返回、响应体逐字节一致**，
唯一的变化是那条 counter 不再出现。这种退化只有断言"counter 存在且带 route"才抓得住——
`verify-ratelimit.py` 第 5 项就是干这个的：

```
✗ yichen_gateway_rate_limited_total 一条都没有：限流兜底处理器没接管，
  429 又成了没有身份的 UNKNOWN
```

负向验证用的开关是 `yichen.gateway.rate-limit.identity-enabled=false`（走 `JAVA_OPTS` 传）。
实测关掉后：auth 27 个 429、order 79 个 429，响应体全部正确，只有身份项红——
这就是"限流没坏、身份坏了"的准确症状。

### 一个 getter 会抛 NPE

`BlockException.getRule()` 文档上返回可空，Sentinel 1.8.9 的 `FlowException.getRule()` 里是
`rule.as(FlowRule.class)`，rule 为 null 直接抛。于是下面这种写法挡不住：

```java
if (x instanceof BlockException b && b.getRule() != null) { ... }   // 调用的那一刻就炸了
```

只能 try 起来兜住再回落 `unknown`。这条是单测抓到的，不是读代码看出来的——
写测试时顺手加了个 `new FlowException("default", (FlowRule) null)`，立刻红。

### 响应要 writeTo 才算真的写出去

`MockServerWebExchange` 上 `handler.handleRequest(...).block()` 只拿到 `ServerResponse`，
状态码仍然是 null——Sentinel 自己是 `response.writeTo(exchange, context)` 才落盘的。测试要同样：

```java
handler.handleRequest(exchange, ex)
       .flatMap(r -> r.writeTo(exchange, CONTEXT))   // CONTEXT 带 ServerCodecConfigurer 的 writers
       .block();
```

否则会误判成"处理器没写状态码"，去改一个本来正确的实现。

### 脚本自己也会卡在阈值边界上

order 路由压测原来是 100 并发 / 50 QPS。100 个请求在本机跑 1.4~2.2 秒，
跨两秒就等于"每秒 50 个以下"，全放行。网关刚重启时连跑两次都是 `{200: 100}`，
脚本报"限流没生效"——其实只是没热，跟限流规则无关。

两处改动：开打前先跑一轮**不计分**的热身 burst（把连接建立和 JIT 的钱先付掉），
压测量提到 200（即使摊到 3 秒，每秒也有 66 个过阈值），断言放宽到
`min_limited=30 / max_passed=170`。冷启动复测稳定在 `{200: 100, 429: 100}`。

判据可以带走：**压测的请求量要明显大于"阈值 × 预期耗时"**，否则测的是网速不是限流。

## 计数器加了，却没有告警去读它

第七十九轮为了"任务停摆能被发现"补了 `yichen_inventory_reconcile_runs_total`，
注释里也写明"计数器就是给这种情况用的"。三轮后回头看：它只被 CI 脚本读过，
`rules.yml` 里一条规则都没引用——坑还在，只是从"看不见"变成"CI 看得见"。

这类漏洞的判据可以带走：**一个"为告警而生"的指标，如果没出现在 `rules.yml` 里，它就没生效。**
做一次反向清点是几行 Python 的事：

```python
used = {name for name in live_metrics if name in rules_text}
```

线上 25 个 `yichen_*` 里 10 个在用，剩下 15 个中有两个是真盲区（对账轮数、回补积压）。

## 新规则怎么证明自己不是对着死序列喊话

promtool 只证明算术对——第八十六轮把指标名写成 `yichen_payment_refund_query_runs_total`
（线上不存在），promtool 照样全绿。所以每条新规则都该配一个"看着它跑"的脚本，
`verify-scheduler-alerts.py` 的 5 项就是这个套路：

1. **A 规则在进程里加载了吗**——文件改了不等于 Prometheus 读了，`kill -HUP` 漏一次就白改；
2. **B 序列是活的吗**——`increase(...[30m]) ≥ 1`，否则规则结构性地永远为假；
3. **C 窗口与节拍匹配吗**——30m ÷ 600s = 3 轮；把节拍调到 1800s 就只剩 1 轮，一次抖动即误报。
   节拍从容器 `.Config.Env` 读，因为 Compose 会把本地默认改成 600s、CI 改成 120s；
4. **D 反误报基线**——积压指标当前必须是 0；
5. **E 指标名真存在吗**——这一项是 promtool 的盲区。

## 两个负向都很便宜

| 手法 | 只红哪一项 | 说明了什么 |
| --- | --- | --- |
| `sed` 改坏指标名，`RULES=/tmp/rules-broken.yml` | E | 改名不会让任何测试变红，只让告警静默失明 |
| `RECONCILE_INTERVAL=1800s` 重建 inventory | C | 规则窗口是跟着节拍走的，不是拍脑袋定的 |

第二个尤其值得做：它验的是"容器声明里的值确实传到了应用"，而不是在脚本里伪造一个参数。

## promtool 的区间是左开的

`increase(x[30m])` 的窗口是 `(t-30m, t]`。我按闭区间估算，认为 45 分钟时窗口里还留着
第 15 分钟那个采样点，于是把"不该报"的断言写在了 45m；实际那里左端点已被排除、窗口内全是平值，
规则从 45m 起就 pending 了，用例直接红在 1h。

写 `alert_rule_test` 时的经验：**pending 的起点要按左开区间算**，`for` 到期时刻 = 起点 + `for`，
中间多留一个采样周期再断言 firing，否则边界上会来回红。

## 「数人头」不该由人做

第九十轮那次数人头是手工的：25 个指标、10 个被引用、2 个真盲区。结论对，但过程不可重复——
下一轮加指标时没人会再数一遍，而"我数过了"这种话活不过两周。

固化之后判据只有一句：**源码里声明的每个 `yichen_` 指标，要么被 `rules.yml` 引用，
要么在 `metric-coverage.yml` 里写清为什么不设规则。** 脚本六项：

| 项 | 查什么 |
| --- | --- |
| A | 声明集合 −（引用 ∪ 白名单）必须为空 |
| B | 有样本集合 −（引用 ∪ 白名单）必须为空（抓动态注册，静态扫描看不到） |
| C | 白名单的键必须是真实指标名，理由 ≥ 12 字 |
| D | 规则引用的指标名必须真实存在（promtool 的盲区） |
| E | 引用但此刻无样本 → 只提示（CI 里有的指标要触发才出现） |
| F | `uri` 模板基数 ≤ 60（按接口分组的前提） |

## 三个负向，各自只红它该红的

| 手法 | 结果 |
| --- | --- |
| 拷白名单到 `/tmp` 删掉「扫描条数」 | A、B 红，C/D/E/F 绿 |
| 拷白名单到 `/tmp` 加个不存在的名字 | 只有 C 红 |
| 拷 `rules.yml` 到 `/tmp` 把 `runs_total` 写成 `runs_totals` | A/B/D 红，C/E/F 绿（E 只提示这个新名字没样本） |

第三个特别值得看：**规则里改错一个指标名，会让 A（指标没人看）和 D（规则指向空气）同时红**，
但 promtool 永远绿。这就是为什么"规则能算"与"规则在看真东西"必须分开测。

## 有样本的指标名不能用 label 接口

`/api/v1/label/__name__/values` 会保留约 5 分钟已消失的名字。负向验证时把指标名改成 `_v2`
跑过一次，接口里就留着 `yichen_order_stock_release_stuck_v2`，脚本把它当成"没人看的新指标"直接假红。
改用 `count by (__name__) ({__name__=~"yichen_.*"})`：没有样本的名字根本不会出现。

## 告警"能算"和"能指出是谁"是两件事

promtool 的输入序列里，`uri` 是我自己写的字符串；真实环境里它来自框架的 URI 模板。
第九十一轮那条按接口分组的 5xx 告警，只有真响一次，才知道 labels 长什么样。

用现成的 503 通路造故障（下单预算 1ms），实测两侧标签不同：

| 位置 | uri | 为什么 |
| --- | --- | --- |
| order-service | `/orders` | 处理器已匹配，模板可用 |
| gateway | `UNKNOWN` | 原样回下游 503 时路由模板没落地 |

所以规则里写了 `uri!="UNKNOWN"`：说不出接口的那条不报警，交给总量规则。
**这个取舍是先看到两条序列、各 48 条，才定下来的**，不是设计出来的。

## 造 5xx 要"慢性打"，不能"瞬间打满"

`rate[2m] > 0.2` 需要两分钟窗口里至少 24 个失败。瞬间打 100 个再停手，rate 会随窗口滑走，
规则永远停在 pending——**测试以"没响"的方式失败，人却容易误判成规则写错了**。
脚本每 2.5 秒打一单（0.4/秒），打到 firing 为止；顺带避开网关 20 QPS 上限（打太快一半变 429，
根本进不了 order 的 503 计数）。

## 单文件 bind-mount 上别用 `sed -i`

macOS 的 `sed -i ''` 会换 inode。`rules.yml` 是 `deploy/prometheus/ → /etc/prometheus` 的单文件挂载，
改名之后容器里那条路径直接消失，Prometheus 报 `error loading rules, previous rule set restored`
——**旧规则继续跑，负向验证看起来"通过"，其实测的是没改的那份。**

判据只有一个：`/api/v1/rules` 里的 `query` 变了没有。宿主文件变了不算。
改文件用原地截断写（`open(p,'w')`），改完 `kill -HUP`，再核对表达式。

## 告警"发了"和"发对了"是两件事

一条告警的全部证据链有三层，各自能看到的东西不一样：

| 层 | 能看到 | 看不到 |
| --- | --- | --- |
| `promtool test rules` | 算术、`for` 到期、静默 | 序列真实存在、标签真实形态、注解渲染 |
| `/api/v1/rules` | 表达式、注解**原文**、规则健康 | 渲染后的文案、推送有没有出去 |
| 接收端收到的 JSON | `summary`/`description` 渲染结果、`status`、`endsAt`、同批几条 | 规则怎么算出来的 |

第三层最靠近运维，却最容易被跳过：脚本里"告警 firing 了"和"群里那句话对不对"是两条断言。
第九十三轮补的三项就是这一层——`summary` 精确比对，`description` 不许留 `{{`/`$value`，
解除时必须有第二条 `status=resolved`。

模板写坏时前两层都是绿的：promtool 只校验语法，`/api/v1/rules` 把 `{{ ... }}` 当普通字符串返回，
规则状态照样 `health=ok`。**只有真收到的那份 JSON 能证明渲染过。**

## 接收端要先清空再断言

接收端的落盘文件是追加写的，上一轮（或上一次失败）留下的记录会被 `find_pushed` 当成这次的证据。
所以脚本开头必须做两件事：接管 9099 上的旧实例（旧实例可能写的是别的文件，而且不会在退出时被清掉），
再把落盘文件截断成空。

同理，`group_by` 的效果只能在同一条记录里看：`alerts` 数组的长度就是"这一页有几条"。
想验"两条规则同时响会不会被拆成两页"，只能数记录，不能数告警。

## Alertmanager 改配置不用重启容器

`POST http://127.0.0.1:9093/-/reload` 返回 200 即可生效，`docker restart` 会丢掉当前告警状态，
负向验证反而变得不可信（重启后重新从 pending 开始，等不到要看的那一段）。

生效判据同样不是"宿主文件改了"，而是 `GET /api/v2/status` 里 `config.original` 的原文——
和 `rules.yml` 那条一样，改文件与进程里跑的东西是两个世界。

## 负向没红，先怀疑改动没生效

改 `send_resolved` 时把缩进写成 `      - send_resolved: true`（多了一个列表符号），
`str.replace` 没匹配到、配置根本没动，脚本当然还是 10/10。当时差点当成"这项断言是假的"。

顺序应该是：先核对进程里的配置（`/api/v2/status`、`/api/v1/rules`），再跑脚本；
对不上就是改动失败，不是断言失效。`assert old in s` 这种前置检查能把这类错误从"跑五分钟看结果"
变成"立刻报错"。

## 端口被占着时，`urlopen` 拿到 200 不代表自己起来了

起一个本地接收端、等它就绪，最自然的写法是"能连上就算好了"。但**上一个脚本留下的实例也在这个端口上**，
它同样回 200，而且写的是另一个文件——脚本于是在空文件上做断言，红得莫名其妙，或者更糟：绿得莫名其妙。

判据必须绑到进程身份上：应答 JSON 里的 `pid` 要等于刚 `Popen` 出来的子进程 pid；
对不上就是 `EADDRINUSE`，新进程已经退出，`poll()` 会立刻返回非 None。

由此有两条规矩：

- 自己起的接收端，退出时必须杀掉（`finally`/`finish` 里都行），不能给下一步留孤儿
- 占用者若不是 `alert-sink.py`，报出来但别杀——9099 是约定端口，不代表机器上只有我们在用

CI 里这类"上一步的副作用毒到下一步"只会显示成后一步失败，位置和根因差三步，日志读起来像告警链路断了。

## 分组键里写着一个标签，不代表告警带着它

`group_by: [alertname, instance]` 读起来很合理，但要做一次反向检查：**每一条规则都带这个标签吗？**
仓库里 19 条规则只有 `YichenServiceDown` 带 `instance`，其余 18 条是 `sum by (application)`。
第二个键恒为空，分组退化成一个键——两个服务的同类告警混进同一页。

这类问题 promtool 看不见（它不管分组）、`/api/v1/rules` 也看不见（它只显示表达式）。
判据只能是"推出去几页、每页里是谁"。

## 分组用 AM 的 API 验，不用等 Prometheus

`POST http://127.0.0.1:9093/api/v2/alerts` 可以塞任意告警，走的是与真实告警**同一条**路由和分组管线。
给探针带上 `probe: case-x` 标签、`endsAt` 设成 45 秒后，三十秒内就能拿到分页结果，跑完自动过期消失。
比造真实故障便宜两个数量级，而且结果确定。

三个细节：

- **页数不等于 POST 次数**：`group_interval` 会重复推未解除的组，按页内容去重再数
- **探针不能重复**：标签完全一样的两条告警会被 Alertmanager 按指纹去重，
  于是一个"合并"的断言在只有一条告警时也会绿——探针要逐条写，不要用下标算
- **探针的 alertname 要独立**：共用真实规则名会让几组探针落进同一个分组键，归因就乱了

## 两家机器人的签名不是一回事

| | 时间戳 | stringToSign / key | 备注 |
| --- | --- | --- | --- |
| 飞书 | 秒 | key = `ts + "\n" + secret`，对**空串**做 HMAC | 参数名 `timestamp`/`sign` |
| 钉钉 | **毫秒** | 消息 = `ts + "\n" + secret`，key = `secret` | 忘了带 sign 回 `310000` |

两处都容易写反：钉钉的 secret 是 HMAC 的 **key**，不是消息的一部分；
飞书恰好反过来（拼接串当 key、消息为空）。抄一份实现当断言（脚本里独立重算），
比"看着像我抄对了"可靠。
## 签名拼接：base64 里的 `+` 会被对端解成空格

把 `sign`、`token` 这类 base64 串原样拼进 URL query 是个隐蔽的坑：`urllib.parse.parse_qsl`
（以及大多数服务端的表单解析）按 `application/x-www-form-urlencoded` 处理，`+` 就是空格。
本地自测时如果抽到的 base64 不含 `+`，一切正常；上了真机，每秒都在掷骰子。

判定方式不是"看起来相等"：断言里把两边都 `repr()` 出来，或者直接比对解码后的字节。
修法是发送侧 `quote(sign, safe="")`。

## 投递失败必须回 502，这是契约不是风格

适配器（`alert-forward.py`）是被 Alertmanager 当 webhook receiver 调的：它回 2xx，AM 就认为送达，
不会重试，也不会再记一笔。所以"失败了也回 200"等于静默丢告警——接收端、日志、看板全都正常。

`verify-alert-forward.py` 的 E 项专门验这一条：把适配器指向一个没人监听的端口，期望 HTTP 502。
负向把它改成 200，只有这一项红。

## `--dry-run` 要验"没发"，不是验"没崩"

`--dry-run` 最容易写的断言是"接口回 200 就算通过"——可它和真的发出去在 HTTP 层长得一模一样。
判据得放在**对端**：假机器人收到的条数在 dry-run 前后必须相同，且那条探针的规则名一次都没出现过。

同理，"投递失败"也不能只看适配器崩不崩：要看它返回的状态码是不是 502（见上一节）。

## 负向验证用副本，别改真文件

`FORWARD=/tmp/fwd-neg1.py python3 scripts/verify-alert-forward.py` 这种入口比"原地改再改回来"安全，
也不会碰到正在跑的适配器。**但重建副本要当心**：

```python
open(p, "w").write(open(p).read().replace(...))   # 错：先截断，读到空串
src = open(p).read(); open(p, "w").write(src.replace(...))  # 对
```

## 被上游截掉的那一部分，载荷里还留着一个数

Alertmanager 的 webhook receiver 支持 `max_alerts`（默认 0，不限）。配上之后 AM 只把前 N 条放进
`alerts`，被截掉的数量单独放在 `truncatedAlerts` 里 —— **接收端不读这个字段，就永远不知道自己少了东西**。

本地实测（AM 0.28.1，`max_alerts: 2`，`POST /api/v2/alerts` 塞 5 条探针）：

```
status=firing  alerts=2  truncatedAlerts=3
字段全集: alerts commonAnnotations commonLabels externalURL groupKey groupLabels receiver status truncatedAlerts version
```

所以适配器的条数一律从「`len(alerts)` + `truncatedAlerts`」两个来源拼，文案写成
`【告警触发】共 2 条（另有 3 条超出上限未列出）`。断言时**两个渠道都要查**：
飞书是首行，钉钉是 `## 告警触发（2 条）` 之后那行引用块。

## AM 的 `config.original` 是重新序列化的，别拿"字段在不在"当判据

改完 `alertmanager.yml` 热加载后用 `GET /api/v2/status` 核对，看到的是 AM 解析后**重新打印**的配置，
默认值也会被写出来。没配 `max_alerts` 时它不是没有这个键，而是：

```
max_alerts: 0
```

因此判据要看**值**：`max_alerts: 2` 生效、撤掉后回到 `max_alerts: 0`；
用 `'max_alerts' not in original` 判断会永远为假，白跑一遍还以为没生效。

## 一条坏数据不能打死一整页

适配器是 AM 的 webhook receiver：它抛异常 → 连接被断/回 500 → AM 认为这一页失败，按退避一直重试，
而这一页里其他正常的告警也永远送不出去。

`verify-alert-forward.py` 的 K 项就是拿这个打靶：`alerts` 数组里混一个字符串（模拟上游中间件改坏字段），
期望前后两条照常渲染、坏的那条占一行 `⚠️ 无法解析的告警条目`、接口仍回 200。
负向把 `format_alert` 换回直接 `alert.get(...)`，抓到的现象是 `HTTP 无响应`（连接直接被断），
不是"少一行"——两者的代价差一个数量级。

同一节里 I 项盯的是缺字段：只有 `alertname` 时标签补 `-`，没有的注解**不许**凭空出现一行
`概要：` 或 `详情：`，文案里也不许出现 `None`。

## 上游内容会伪造你的结构

`alert-forward.py` 的正文是拼出来的 markdown：`## 标题`、`---` 分节、`> 引用`。
这些结构全部来自**我们自己的代码**——只要标签/注解的值原样塞进去，上游就能改结构：

```
description: "第一行\n\n---\n\n## 伪造标题\n> 另有 99 条超出上限未列出"
```

钉钉里会真的多出一个分节和一个标题；`> 另有 99 条…` 甚至能伪造出"告警被截断"的提示，
让人以为后面还有几条没发出来。

做法是 `flatten()`：所有标签/注解的值压成一行，结构只由代码决定。
断言不能写成子串匹配（`"伪造标题" not in text`）——压平后它本来就该作为正文出现，
在「详情：」那一行里。要盯的是**行首**：`line.startswith("## ")`、`line.startswith("---")`、
`line.startswith("> 另有")` 一个都不能有；再补一条结构性判据：分节符个数必须恰好等于「展开条数 - 1」。

## 机器人对长度有硬上限，页里条数不是你想发多少就多少

钉钉官方文档：markdown 消息的 `text` **最大不超过 5000 字符**（超了直接拒收）。
适配器被拒 → 回 502 → Alertmanager 退避重试同一页 → **这一页永远发不出去**，而且日志里只有重试。

本地实测（100 条带 description 的告警）：

| 配置 | 钉钉 markdown 正文字符数 |
| --- | --- |
| 不设限（`--max-alerts-per-message 0 --max-chars 0`） | 21699（超上限 4 倍多） |
| 只留字符预算（`--max-chars 4500`） | 4363，展开 20 条 + 「…还有 80 条未展开」 |
| 默认（条数 20 + 字符 4500） | 4363，展开 20 条 + 同上 |

所以适配器有两道闸：**条数**（可读性）与**字符预算**（能不能发出去），两者独立。
断言 M 专门把条数闸关掉，只留预算——这样才证明预算自己站得住，不是靠条数闸顺带挡住的。

## 「接管」和「已启动」都得有证据，否则会稳定地骗人

`scripts/verify-alert-rules.sh` 会在 9099 起一个接收端。端口上残留着上一次的进程时，
脚本原本的逻辑是：`kill -9` → `sleep 1` → 起新的 → `✓ 已启动接收端`。三步都没核对。

实测（残留一个写同一文件的接收端）：

```
· 上一个接收端（pid 18029）没被清掉，已接管重启
✓ 已启动接收端（pid 18322，写 /tmp/yichen-alerts.jsonl）
✓ 接收端收到了这条告警（路由 + webhook 地址都通）
结果：5 通过，0 失败     ← 全是假话：18322 早死了，端口上还是 18029
```

而且这个假绿**会自我维持**：`cleanup` 杀的是那个已经死掉的 `$SINK_PID`，老进程永远活着，
下一次跑还是"接管重启"，还是"5 通过"。不核对 pid 的分支，不只是不知道失败，还会一直替失败盖章。

现在的判据（和 python 脚本那边一致）：

- 起完轮询 `GET /`，**答话的 pid == 刚起的 pid** 才算起来了，否则报出两个 pid + 日志尾行；
- `kill -9` 之后 `kill -0` 确认真的死了，没死直接判红退出（后面再绿也没有意义）；
- 端口被别人的接收端占着（写别的文件）时**不动那个进程**，只报出它的 pid 和落盘路径。

## 接收端要在"开监听"之前就证明自己能落盘

`alert-sink.py` 原来只在收到 POST 时才 `open(out, "a")`。落盘路径写不进去时：

- 它照样 `GET /` 回 200、POST 也能应答 —— 调用方以为"接收端起好了"；
- 真正的问题是文件写不进去，可脚本要等 50 秒的 `ROUTE_TIMEOUT` 才判"没收到"，
  报的还是"检查 Alertmanager 的 receiver 地址"。

现在启动时先试写一次，失败立刻退出并打印原因，调用方马上拿到：
`✗ 接收端没起来：起的 pid=31184，端口 9099 上答话的是（无人应答）` +
`日志尾行：[sink] 无法写入 /nonexistent-dir/x.jsonl：[Errno 2] No such file or directory`。

顺带一个 bash 细节：`2>/dev/null > "$OUT"` 里重定向是从左往右生效的。把 `2>/dev/null`
写在后面时，`> "$OUT"` 失败的那条报错还没轮到被吞掉，就直接打到终端上抢戏了。

## 塞进去的探针，要验它清干净了

`verify-alert-rules.sh` 每次都会往 Alertmanager 塞一条 `YichenRouteProbe`。以前解除请求写在
`cleanup` 里、带 `|| true`——**发没发成功、AM 认没认，没人看**。

先量清楚"不清会怎样"（本地 `resolve_timeout: 1m`，塞一条不带 `endsAt` 的探针，每 10 秒查一次）：

| 时刻 | `/api/v2/alerts` 剩几条 | `endsAt` |
| --- | --- | --- |
| +10s ~ +50s | 1 | `startsAt + 60s` |
| +60s 起 | 0 | — |

AM 会自己补 `endsAt = now + resolve_timeout`，到点失效；这 1 分钟里接收端会多收一条
`resolved` 推送（`send_resolved: true`）。所以不清的直接后果是多一条噪声 + 下一次跑
的前置检查看到"上次没清"，不是"每小时重推一遍"。

现在的做法：

- 前置检查从 `/api/v2/alerts` 里主动捞同名探针（**任何 instance**）并清掉，顺带打印条数；
- 结尾加一节断言：解除 → 轮询最多 10 秒 → 必须归零，否则判红并打出残留 JSON。

负向就是把 `resolve_probes()` 改成空操作：`5 通过 1 失败`，红的是「还有 1 条 YichenRouteProbe
没解除」，退出码 1。

一条经验：**写注释也要按实测写**。这轮第一版注释写的是"repeat_interval 1h，每小时重推一遍"，
量完才发现探针活不过 `resolve_timeout`——错的因果比没有注释更坏，它会把下一个人带偏。

## 收到 ≠ 收对了：载荷里的 receiver 和分组也得对得上

`verify-alert-rules.sh` 第二节原来只干一件事：`grep -q "$PROBE_INSTANCE" "$OUT"`。
告警到了就算过。可是**送出去的那份载荷长什么样，从来没验过**：`route.receiver` 指到
哪个 receiver、`group_by` 分出来的 `groupLabels`/`groupKey` 对不对，全凭配置"看起来对"。
第 93/94 轮在 python 适配器那边验过载荷字段，shell 这半边一直是空的。

现在的第二节多一条断言，从落盘 JSON 里挑出带本次探针的那条记录，逐项对：

| 字段 | 期望 | 不对会怎样 |
| --- | --- | --- |
| `receiver` | `local-sink`（可用 `RECEIVER=` 覆盖） | 群机器人那边收不到，或者收到的是另一条路由的页 |
| `groupLabels.alertname` / `.instance` | 本次探针 | `group_by` 被改坏，"一次故障一页"退回各种揉在一起 |
| `groupKey` | 含 `alertname="…"` 与 `instance="…"` | 同上，且说明分组键与 `groupLabels` 不一致 |
| `alerts[].status` | `firing` | 探针被当成解除通知推走 |

两个负向，都是一次只红一条：

- 把 `alertmanager.yml` 的 receiver 改名 `local-sink` → `local-sink-x`（`route.receiver`
  同步改）并热加载：投递照旧成功、旧断言照旧绿，新断言红
  `receiver='local-sink-x'，route.receiver 应该是 'local-sink'`——**这正是旧断言会放过的那类故障**。
- `group_by: [alertname, application, instance]` 改成 `[alertname]`：红两条
  （`groupLabels.instance 不是本次探针`、`groupKey 里缺 instance="…"`）。

**自己写错的一次**：第一版把 `receiver` 也算进 `groupKey` 的判据，结果健康的配置直接红——
实测 `groupKey` 的真实形态是 `{}:{alertname="YichenRouteProbe", instance="probe-…"}`，
前半段是路由匹配器的哈希，**receiver 不在里面**（它是独立字段）。断言要按数据的真实形态写，
不能按"我以为它长这样"写。

## 「从 AM 里消失」不等于「群里收到已恢复」

上一节保证探针解除后 Alertmanager 里归零。可是**归零只是 AM 自己的账**：`send_resolved`
一旦被改成 `false`，群里永远不会收到"已恢复"，而上一条断言照样绿。实测时序（本地
`group_interval: 30s`）：`firing` 落盘后 30 秒，`resolved` 那条到。

现在的第三节多一条断言：解除后轮询落盘文件（最多 `RESOLVED_TIMEOUT`，默认 90 秒），
要求出现本次探针的 `resolved` 记录，并验 `receiver`、**载荷顶层 `status`**、以及 `endsAt`
不是空值 / 零时刻（`0001-01-01…` 是 AM 对"没解除时间"的占位）。

负向：`send_resolved: true → false` 热加载 → `7 通过 1 失败`，红的是
`✗ 解除通知不对：只有 firing（1 条），没有任何 resolved——send_resolved 被关了？`，退出码 1；
还原后复跑 8/8。

**自己写错的一次（这轮的第二次）**：轮询用的是 `grep -q '"status":"resolved"'`，而落盘是
`json.dumps` 默认分隔符，实际写出来是 `"status": "resolved"`——**冒号后有一个空格**，grep
永远不中。表现很阴：断言最后的 python 校验又读了一遍文件、结论是对的，只是等满了整个
90 秒超时，日志里那句"93s 内"才把这个空转暴露出来。改成
`grep -qE '"status"[[:space:]]*:[[:space:]]*"resolved"'` 后 28 秒就返回。
**拿字符串去匹配 JSON，得按真实序列化形态写**，或者干脆用解析器。

还有一条顺带捡到的：`firing` 记录的 `endsAt` 是 `0001-01-01T00:00:00Z`（AM 的零时刻），
所以"endsAt 有值"这种判据只在 `resolved` 上才有意义。

## promtool 只管"触没触发"，不管"触发之后带什么标签"

19 条规则里有 18 条靠 `sum by (application)` 出标签，`group_by` 也是
`[alertname, application, instance]`。可**没有任何一处验过：这些规则真的会带出 `application`**。
promtool 的 `exp_labels` 只在写了断言的地方才校验，而 19 条里有 2 条压根没有用例。

一查就找到两条：

| 规则 | 原表达式 | 后果 |
| --- | --- | --- |
| `YichenOrderSlow` | `histogram_quantile(0.95, sum by (le) (…))` | 连 `application` 一起被 `by` 掉了，`uri` 也没留；哪个服务慢说不出来，只会挤进 `application=""` 那一页 |
| `YichenRateLimited` | `sum by (route) (…)` | 同上，只剩路由 |

改法：`sum by (le, application, uri)` / `sum by (application, route)`，注解里用
`{{ $labels.application }}`、`{{ $labels.uri }}` 写清是谁；并给 `YichenOrderSlow` 补上第一条
用例（order-service 的 `/orders` P95≈4.8s 要报、payment-service 同样 10 QPS 但不报、流量停了要
自己解除）。用例组从 24 组涨到 25 组。

护栏分两层：

- **静态 lint**（第 1 节）：解析 `rules.yml`，每条规则的表达式里必须有一个 `by (...)` 标签列表
  含 `application`；唯一例外是抓 `up{...} == 0` 的那条（它带 `instance`，本来就按实例分页）。
- **端到端**（第 3 节）：塞两条同名真规则 `YichenJvmHeapHigh`，application 分别是
  `order-service` / `payment-service`，要求**两页**：`groupKey` 不同、每页一条、`receiver` 正确；
  随后把这两条解除，并断言它们没留在 AM 里（它们和真规则同名，留下来就是污染）。

两个负向：

- `RULES=/tmp/rules-noapp.yml`（把 `by (le, application, uri)` 改回 `by (le)`）→ 只红 lint 一条：
  `✗ 这些规则的表达式丢了 application：YichenOrderSlow：…`；
- `group_by` 去掉 `application`（`[alertname, instance]`）→ 只红第 3 节：
  `✗ 真实规则的分页不对：一页里挤了 2 条 YichenJvmHeapHigh（application=None）；分页里的 application=[None]，期望两个服务各一页；groupKey 只有 1 个不同值`。

**自己写错的两个**：

1. lint 第一版写的是 `if "by (application" in expr`——字符串匹配，`by (le, application, uri)`
   里 application 排在后面，**改好的规则照样判红**。改成用正则取出每个 `by (...)` 的标签列表再判成员。
2. 解除通知的等待条件第一版是 `grep -q '"status": "resolved"' "$OUT"`——**整份文件**里出现任何
   一条 resolved 就算数，第 3 节那两条自造规则的解除通知正好撞进来，等待提前结束、紧接着的校验
   又因为"探针没有 resolved"判红。改成把校验函数本身当轮询条件：只看本次探针的记录。

## 告警里写给运维的入口，得真的能打开

19 条规则的注解里散着 9 个 `GET/POST /internal/...`——那是事故当下唯一的线索（哪个接口看毒单、
哪个接口重开事件）。这些路径从没人打过：接口改名、挪到别的服务、鉴权把整个 `/internal` 挡掉，
配置看着都对，出事那天才发现 404。

第 4 节从 `rules.yml` 的注解里把 `(方法, 路径)` 抽出来，逐条真打：

| 入口 | 验法 | 结果 |
| --- | --- | --- |
| `GET /internal/orders/stock-release/stuck?maxAttempts=5` | 带 `X-Internal-Key` 真打，要求 200 且 `"code":200` | :8204 200 |
| `GET /internal/refunds/unsettled` | 同上 | :8205 200 |
| `GET /internal/orders/events/dead` | 同上 | :8204 200 |
| `GET /internal/orders/events/summary` | 同上 | :8204 200 |
| `GET /internal/inventory/logs/{orderNo}` | 占位符换成 `probe` 再打 | :8203 200 |
| `POST /internal/orders/events/reopen` | **不真打**：`OPTIONS` 看 `Allow: POST`，再不带凭证 `POST` 一次要求 401 | :8204 路由在、401 |
| `POST /internal/refunds/retry/run` | 同上 | :8205 路由在、401 |
| `POST /internal/payments/query/job/resume` | 同上 | :8205 路由在、401 |
| `POST /internal/orders/stock-release/retry` | 同上 | :8204 路由在、401 |

POST 的三条**故意不执行**：重开死信、触发退款重试、恢复定时任务都会改真实状态，验路由存在性够
了——`OPTIONS` 对不存在的路径回 404、对存在的回 200 + `Allow`，比"不带 key 反正 401"可靠
（这个服务的安全过滤器在路由之前就把所有 `/internal/**` 挡成 401，光看 401 区分不出路径对不对）。

负向：把 `stuck?maxAttempts=5` 写成 `stuckk?maxAttempts=5` → 只红一条
`✗ 告警指向的入口打不开：GET /internal/orders/stock-release/stuckk?maxAttempts=5 在 5 个服务端口上都打不开；`，11 通过 1 失败。

**自己踩到的三个**：

1. 抽取正则漏了中文句号：`…/internal/inventory/logs/{orderNo}。` 把 `。` 一起吞进路径，而
   `{orderNo}` 是自由变量，`probe。` 照样被路由接住回 200——**假绿**。正则字符类补上 `。` 才干净。
2. `/etc/prometheus/rules.yml` 是 **`:ro` 单文件 bind mount**：`docker cp` 报
   `device or resource busy`、容器里 `cat >` 报 `Read-only file system`。改规则的正确姿势一直只有
   一个——**改宿主文件，再 `kill -HUP 1`**（挂载点会看到宿主的新内容）。
3. 顺带发现注解里写着"当前 -Xmx384m"，可 compose 是 `-Xmx320m`、CI 是 `-Xmx256m`——**三处对不上**。
   已改成"堆上限见部署时的 JAVA_OPTS：本地 320m、CI 256m"，并把 `rules_test.yml` 的期望文案一起改。

## 适配器读的那份载荷，得是 Alertmanager 真推过来的

`verify-alert-forward.py` 的 13 项全绿，可它喂进去的 JSON 是**手写的**：`{"alerts": [{"labels": …,
"annotations": {"summary": …}}]}`。这套结构是人脑里的 AM 载荷，不是 AM 真发出来的那份。真实 AM 会
多带 `receiver`、`groupLabels`、`groupKey`、`status`、`externalURL`、`truncatedAlerts`，
`annotations` 的键也是"规则里怎么写就怎么来"——`{{ $labels.uri }}` 渲染完是 `/orders` 还是
`/orders/{orderNo}` 全看标签。字段名一旦对不上，适配器读到 `KeyError` 就静默跳过，群里一条也没有。

所以第 5 节换成"让 AM 真推一条到适配器"：

```text
塞 YichenBotProbe（labels 带 bot="true" + instance）
  → AM 按 routes 里的 bot="true" 子路由推到 :9100
  → 适配器 --dry-run --verbose：只翻译、只打日志、不发群
  → 断言日志里有"收到 firing 1 条"、有 summary 正文、有"已投递 feishu"
```

断言 12 → 15 项，实跑 15/15、退出码 0，48 秒。

### 子路由一旦命中，父路由的 receiver 就不收了

这是配这条链路时最反直觉的一处。`route.receiver: local-sink` 是所有告警的兜底，可只要某条子路由
命中，**父路由自己的 receiver 就不再收这份告警**——`continue: true` 只表示"继续看后面的兄弟路由"，
不是"回头也给父路由发一份"。所以：

- 想两条链路各收一份，子路由要显式 `continue: true`，且最后得有一条 **catch-all**
  （`matchers: ['alertname=~".+"']` → `local-sink`）把"没走 bot 分支"的告警接回去；
- 负向匹配（`bot!="true"`）看着更自然，但 AM 的负向匹配器**匹配"标签不存在"、不匹配"标签有值但不是
  true"**——带 `bot="true"` 的告警在这里就是不匹配，catch-all 用 `alertname=~".+"` 才稳。

第 5 节的第二条断言就是验这个：适配器收到之后，**本地接收端也必须收到同一份**。负向 `continue: false`
→ 只红一条 `✗ 本地接收端没收到带 bot="true" 的告警——路由写成 continue: false 了？`，14 通过 1 失败。

### 摘除不是"解除"的同义词

`YichenBotProbe` 走两条路由，AM 要等 **resolved 通知在两个 receiver 上都发完**才把它从
`/api/v2/alerts` 摘掉，实测 ~50s。第 5 节不在这儿等，解除完打个 `· 已解除 … 留到第 6 节`；
第 6 节本来就要等 ~30s 的 resolved 通知，顺手在同一时刻核对它真的没了——不额外花时间。

（一开始在第 5 节里写"解除后 10 秒内状态变 resolved"是错的：AM 是**按 group_interval 的节拍**处理
告警的，30s 一拍，状态翻得比 curl 慢得多，实测直接红在 `状态还是 active`。）

### 自己踩到的

1. 适配器没吃到东西时的日志尾只有 `[forward] 监听 :9100，渠道 feishu（dry-run）`——一行都没进来，
   和"进来了但没读懂"是两种故障。负向 `group-bot` 的 url 改成死端口 `:9109` 就是这种：
   只红 `✗ 适配器没吃到或没读懂 AM 的载荷（日志尾 3 行：…）`，14 通过 1 失败。
2. `cleanup` 里要额外 `kill -9` 适配器：它和接收端一样是 `nohup python3 &` 起来的，`kill`（TERM）
   对小 python 脚本不生效，不补 `-9` 会留下占 :9100 的孤儿，下一轮第 5 节就起不来。
3. 在子路由里写 `group_wait: 5s`、父路由保持 10s 之后，"同一条告警进了两个 receiver"这件事
   **两边的时序不一样**：适配器 5s 就到，本地接收端要等到 10s。断言"两边都收到"时，等待窗口要按
   慢的那条给（`ROUTE_TIMEOUT`），否则会稳定地假红一次。

## `truncatedAlerts` 只在真被截断时才出现，手写 JSON 证明不了它

适配器里 `truncated_count()` 读 `payload["truncatedAlerts"]`，`verify-alert-forward.py` 也有一条用例
喂着 `{"truncatedAlerts": 2}` 验它——可那个字段同样是**手写**的。真实 AM 只在"这一页被
`max_alerts` 截过"时才写它，平时根本没有；字段名读错（`truncated_alerts`、`truncated`）时函数
静默返回 0：群里照常收到一页，被截掉的那几条谁也不提，而值班的人以为"一页就这些"。

第 6 节的做法是把"被截断"这件事**造出来**：

1. 备份 `deploy/alertmanager/alertmanager.yml`，给 `group-bot` 的 `webhook_config` 临时加
   `max_alerts: 1`，热加载，并要求 `config.original` 里真出现 `max_alerts: 1`；
2. 塞两条**分组键相同、只有 `pod` 不同**的 `YichenTruncProbe`（`pod` 只影响 fingerprint，
   不进分组键）→ AM 把它们压成一页、只带 1 条、其余计数；
3. 断言适配器日志里有 `收到 firing 1 条（另有 1 条被 Alertmanager 截断）`，
   且群文案是 `共 1 条（另有 1 条超出上限未列出）`、被截掉的 `probe-b` 的概要没混进来；
4. 立刻还原配置、热加载，再断言生效配置里**只剩默认的 `max_alerts: 0`**。

断言 15 → 18 项，实跑 18/18、退出码 0，77~99 秒（多了两次热加载和 ~6 秒等截断页）。

### 判据里最容易假绿的两处

- **`config.original` 会把默认值也序列化出来**：还原后 grep `max_alerts` 永远命中——
  命中的是 `max_alerts: 0`。判据只能比 `max_alerts: 1`。
- **上一轮遗留的 resolved 通知会晚到**：AM 在没人收的时候会重试投递，脚本一起来就把旧通知灌进
  新日志。第一次跑它就撞上了——`✓ 适配器读到了真实的 truncatedAlerts（0s：resolved 1 条（另有 1 条
  被 Alertmanager 截断））`，0 秒、状态还是 resolved，**这一轮的 firing 还没发出来**。所以判据必须
  限定 `收到 firing 1 条（…）`，并且文案断言要带本次运行特有的 `instance`（塞进 `summary`，
  形如 `截断探针-probe-a-trunc-1797760004-75375:0`）。

### 自己踩到的：`grep` 把稀疏文件当二进制

为了"只看这之后的新内容"，第一版在 POST 之前写了 `: > "$ADAPTER_LOG"`。适配器是用
`nohup … >"$ADAPTER_LOG"` 起的，**fd 的写偏移还停在老位置**，截断后它继续往老偏移写，
文件前 2KB 全是 NUL —— `grep` 判定为二进制、`grep -c` 直接回 0，两条断言一起红，看着像
"AM 没截断"。改成记字节数 + `tail -c +$((LOG_MARK+1))` 才干净。

## 两页同时推过来时，日志会被并行 print 拼成一行

第 7 节塞两条 `YichenPageProbe`（`application` 不同 → AM 拆两页），期望适配器各发一条消息。
第一次跑直接红在 `应该收到 2 次 firing、每次 1 条，实际 1 次`，可日志里明明有两页的内容：

```text
[forward] 19:31:36 收到 firing 1 条[forward] 19:31:36 收到 firing 1 条
```

`ThreadingHTTPServer` 下两页是两个并行的 handler，一次 `print` 是"写正文"+"写换行"**两次
`write`**，撞在一起就成了上面这样：两页挤一行，第二条的标题也被拼进了第一条的正文尾部
（`…yichen-order-ser[forward] 19:31:36 收到 firing 1 条`）。**按行数断言的人会以为丢了一页**，
日志本身也没法拿来看。修法是给 stdout 加一把锁、整条（含换行）一次写出去：

```python
SAY_LOCK = threading.Lock()
def say(text):
    with SAY_LOCK:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
```

这不是"为了测试而改日志"：真出事的时候，值班的人就是靠这几行判断哪一页发没发出去。

## 一页属于谁：把 `groupLabels` 写进标题

分组键是 `[alertname, application, instance]`，同一条规则在两个服务上响，AM 就拆两页。
适配器对每页各发一条消息——可两条消息的头行原本都是 `【告警触发】共 1 条`，**长得一模一样**：

- 看不出它们是同一次故障的两页，还是两次互不相干的故障；
- 看不出哪一页对应哪个服务，想回滚得回 AM 里翻 `groupLabels`。

第 7 节要求头行写上分组键（`alertname` 跳过，它跟正文第一行重复；值截到 40 字符）：

```text
【告警触发】共 1 条 · application=yichen-order-service · instance=page-1797766411-92064-order
【告警触发】共 1 条 · application=yichen-payment-service · instance=page-1797766411-92064-pay
```

顺序上是"条数 → 截断提示 → 分组身份"：`共 N 条（另有 X 条超出上限未列出）` 这段前缀是既有断言
的判据，分组身份只能挂在它后面。

断言 18 → 20 项，实跑 20/20、退出码 0，91 秒；适配器单测同步加了 N 项（13 → 14 项）。

负向：让 `group_tag()` 直接 `return ""`（标题退回 `【告警触发】共 1 条`）→ 只红
`✗ 分页标题不对：没有一条头行指向 order 那页的 instance；没有一条头行指向 payment 那页的 instance；`，
19 通过 1 失败。

## 恢复页要能看出"响了多久"，但 API 造出来的探针永远算出 0 秒

解除页和触发页正文原本一模一样（只差标题两个字和 🟢），长列表里很容易被当成"又响了"。
给每条 resolved 的告警补一行 `持续：4 分 12 秒`（`startsAt` → `endsAt`，支持 秒/分/小时/天 四档）。

三处不能凭直觉写：

1. **firing 的 `endsAt` 不是结束时间**，而是"再评估一次的时刻"（AM 给的是评估时刻 + `resolve_timeout`，
   永远在未来）。拿它算会写出 `持续：1 分` 这种假时长——所以只对 `status=resolved` 的条目算。
2. **`endsAt` 早于 `startsAt` 也算不出来**（AM 补 `resolve_timeout` 的边界、手工塞的探针都会这样）。
   这种宁可不写，也不要写一个负数——值班的人会按这个数判断影响面。
3. **`POST /api/v2/alerts` 带 `endsAt` 时，AM 会把 `startsAt` 也写成那一刻**。实测落盘里
   `startsAt == endsAt == 2020-01-01T00:00:00Z`，于是探针的恢复页必然是 `持续：0 秒`。
   塞一个"5 分钟前的 `startsAt`"也没用，AM 就是重新写记录。**真实时长只有真规则给得出**
   （`YichenJvmHeapHigh` 那类由评估生成的告警）。

所以断言分两层：`verify-alert-forward.py` 的 O 项用合成载荷验**格式分段**（`4 分 12 秒`、firing 不写、
`endsAt` 早于 `startsAt` 不写）；第 8 节用本轮真实的解除页验**这一行真的写出来了、格式对**
（值必然是 `0 秒`，不硬要求非零）。

断言 20 → 21 项（适配器单测 14 → 15 项），实跑 21/21、退出码 0，93 秒。

负向：让 `duration_text()` 直接 `return ""` → 只红
`✗ 恢复页里没有「持续：N 秒/分/小时/天」——值班的人只能自己去减 startsAt 和 endsAt`，20 通过 1 失败。

## 接收端也有同一个"并行 print 拼一行"的毛病

上一轮给适配器的 stdout 加了锁，这一轮在第 8 节边上翻接收端的日志，看到一模一样的形态：

```text
[sink] resolved YichenJvmHeapHigh payment-service[sink] resolved YichenBotProbe bot-…:0
```

`alert-sink.py` 也是 `ThreadingHTTPServer`，同样每个告警一条 `print`——两页同时到就拼在一行。
按行 grep 的人会以为少了一条。已改成同样的 `SAY_LOCK`（`say()` 整条含换行一次写出去），
跑完 `grep -c "resolved.*\[sink\]"` 为 0。

## 「持续：45 秒」到底是算出来的还是写死的，只有真规则能证明

第一百零八轮给解除页补了 `持续：N 秒`，但两层证据都到不了"数值真"：

- `verify-alert-forward.py` 的 O 项喂的是**合成载荷**，只能证明分段格式对；
- `verify-alert-rules.sh` 第 8 节用的是 `POST /api/v2/alerts` 造的探针，而 AM 收到带 `endsAt`
  的 POST 时会把 `startsAt` 一起写成那一刻，那条恢复页必然是 `持续：0 秒`。

真实时长只有**规则自己评估出来的告警**给得出。`scripts/verify-alert-span.py` 用生产里现成的
`YichenServiceDown`（`up{job="yichen-services"} == 0`、`for: 1m`）跑一次完整闭环：

```text
docker stop user-service  →  up{instance="user-service:8201"} == 0  →  for 1m  →  真 firing
docker start user-service →  up 回到 1                                →  真 resolved →  适配器渲染「持续：…」
```

六项断言：A 前置（容器在跑 / `up=1` / 无残留告警 / 适配器就绪 / 临时路由已生效）、
B 停掉后真的 firing、C 起回来后告警自己消失、D 解除页里有 `持续：` 且 > 0、
E 那个数与"AM 里真的响着的窗口"吻合、F 临时路由已从配置里摘掉并热加载。

### 一、真实规则不带 `bot` 标签，适配器根本收不到它

第一版脚本没改 AM 配置，直接跑：**3/5 通过**，B、C 都绿（72 秒真 firing、54 秒真恢复），
但 D、E 红——适配器日志里一条都没有。

原因是第一百零五轮把 `group-bot` 挂在了 `matchers: ['bot="true"']` 这条子路由上，而
`YichenServiceDown` 的 labels 只有 `alertname`/`application`(空)/`instance`/`severity`，
没人给它加 `bot`，于是它只走 catch-all 的 `local-sink`（:9099）。

所以脚本自己在 `routes:` 后面插一条 `matchers: ['alertname="YichenServiceDown"']` →
`receiver: group-bot`、`continue: true`，热加载，按 `GET /api/v2/status` 的 `config.original`
确认吃进去了，跑完再写回备份并复查生效配置里查不到这条 matcher（F 项）。

**必须排在 catch-all 前面**：路由按顺序匹配，`alertname=~".+"` 那条没有 `continue`，命中就停。

### 二、判据里最容易假绿的一处：拿停机时长当基准

第一版 E 项比的是"算出多少秒 vs 容器停了多久"。实测停机 73~81 秒、算出 60 秒，误差 13 秒"通过"了，
但那是两件事：`startsAt` 是 `for: 1m` 满足之后才算的，停机窗口里那 1 分钟 pending 不算"在响"。
于是把基准改成**我们亲眼看到它在响的窗口**（`t_gone - t_fire`，轮询 AM API 得到的端点），
容差 90 秒。实测：算出 45 秒 / AM 里响 45 秒（误差 0 秒）；另一次 45 秒 / 42 秒（误差 3 秒）。

负向证明 D 单独不够用：把 `alert-forward.py` 副本里的 `seconds = int((ended - started).total_seconds())`
改成 `seconds = 5999`，跑出来 **D 依然绿**（`持续：1 小时 39 分`，只要求"有且 >0"），
E 立刻红：`✗ 算出 5940 秒，AM 里响了 45 秒，差 5895 秒——这是写死的还是算错了？`，5/6 通过。

### 三、自己踩到的：`git restore` 换掉了 inode，单文件挂载当场失效

第二次跑的时候 `installed` 漏了 `global`，F 没执行，`alertmanager.yml` 里留下了临时路由。
顺手用 `git restore` 还原——AM 立刻开始报
`msg="Loading configuration file failed" err="open /etc/alertmanager/alertmanager.yml: no such file or directory"`，
`/-/reload` 返回 **500**，生效配置里还是旧的那份（带临时路由）。

原因：`alertmanager.yml` 是 `:ro` 的**单文件** bind mount，Docker 挂的是那个 inode。
`git restore` 是"新文件 + rename"，inode 变了，容器里那份挂载就指向一个已消失的文件。
只有 `docker compose up -d --force-recreate alertmanager` 能重新绑定。

所以脚本还原时一律**原地写**（`open(path, "wb")` 截断同一个 inode，不换文件），
这也解释了为什么"改了配置热加载 200"之后还得再查一次 `config.original`——200 只说明 AM 收下了请求。

### 四、顺带补的健壮性

- `http()` 原来只 catch `HTTPError`，端口刚被 kill、监听还没起来时 `URLError` 直接抛栈，
  整个脚本崩在 A 前置里；改成 `(URLError, OSError)` → 当成"没拿到"，探测本来就是轮询。
- `finally` 里除了把 `user-service` 拉回来，还要检查备份文件在不在、在就还原配置——
  Ctrl-C 或断言中途 `sys.exit` 都不会把 AM 留在带临时路由的状态。

实跑：**6/6 通过、退出码 0、2 分 25 秒**（真 firing 75 秒 + 真恢复 45 秒 + 等解除页 ~30 秒）。

## 「持续：30 秒」和实际停机 79 秒对不上，谁也不信这个数

第一百零九轮用真规则把时长验成真值之后，同一个场景的两组数摆在一起就很扎眼：

```text
docker stop user-service  →  停机 79 秒
解除页：持续：30 秒（从开始响算起，不含判定等待）
```

两个数都没算错：`持续 = endsAt - startsAt`，而真实规则的 `startsAt` 是 `for: 1m` 满足之后才
开始算的（实测：停机 75~81 秒、算出 30~60 秒，差值就是那条 `for` 的等待）。问题在于**文案没写口径**，
值班的人看到 `持续：30 秒` 会先怀疑"是不是算错了"，再去翻 AM——多绕一圈，还可能据此低估影响面。

所以给「持续：」这一行补一句括号说明：`持续：30 秒（从开始响算起，不含判定等待）`。

### 一、说明文字里刻意不放数字

三处解析都按"`持续：` 后面的第一个数值段"取时长：`verify-alert-span.py` 的 `span_seconds()`、
`verify-alert-rules.sh` 第 8 节的内联 python、适配器单测的字符串断言。说明里一旦出现
"不含 1 分钟 `for` 等待"这种写法，`1 分钟` 会被算进时长，数字当场变成 90 秒。

所以说明固定为 `（从开始响算起，不含判定等待）`——没有数字。`span_seconds()` 另外加了
`split("（")[0]`：以后谁往说明里加数字，也不该被算进时长（这是给未来的自己留的后路，
不是当前行为的依据）。

### 二、三处断言一起改，一处不改就是假绿

| 位置 | 原来的断言 | 现在 |
| --- | --- | --- |
| `verify-alert-forward.py` O 项 | 含 `持续：4 分 12 秒` | 还要含 `不含判定等待`（代码用 `elif`，缺数字和缺口径分别报） |
| `verify-alert-rules.sh` 第 8 节 | 有 `持续：N 秒/分/小时/天` | 再加第 22 项：这一行里有 `不含判定等待` |
| `verify-alert-span.py` D 项 | 有数字且 > 0 | 数字 > 0 且同页有 `不含判定等待`，否则单报"有数字（45 秒）但没写" |

第 8 节那条**没有新增等待**（复用第 8 节已有的解除页），只是从同一个 `span_line` 再 grep 一次，
所以 21 → 22 项、耗时 78 秒基本没变。

### 三、负向：只改文案，其他都不动

把 `alert-forward.py` 复制一份、`f"持续：{span}{SPAN_NOTE}"` 改回 `f"持续：{span}"`：

- `FORWARD=/tmp/forward-nonote.py python3 scripts/verify-alert-forward.py` → 只红 O
  `「持续」后面没有口径说明，值班的人不知道它不含 for 等待（实际 ['持续：4 分 12 秒']）`，14/15；
- `FORWARD=/tmp/forward-nonote.py python3 scripts/verify-alert-span.py` → 只红 D
  `有数字（45 秒）但没写「不含判定等待」`，5/6——E 照样绿，说明**数字对不等于文案能看懂**，
  这两件事必须分别有断言。

### 四、实跑

- `bash scripts/verify-alert-rules.sh`：**22/22、78 秒**，第 8 节实页
  `持续：0 秒（从开始响算起，不含判定等待）`（探针的 0 秒不变，口径照样在）；
- `python3 scripts/verify-alert-span.py`：**6/6、117 秒**，真规则页
  `持续：30 秒（从开始响算起，不含判定等待）`，E 项 AM 里响了 30 秒、误差 0，停机 79 秒；
- `python3 scripts/verify-alert-forward.py`：**15/15**。

## 流量驱动的规则解除时，身份会不会跟着丢、时长还成不成立

上一轮只用 `YichenServiceDown`（`up == 0`）验过解除页：那条规则天然带 `instance`，而且是"有没有"
型。`YichenHttp5xxByUri` 是另一类——`rate[2m] + for 1m`、`sum by (application, uri)`，解除的时候
Prometheus 那边的序列已经没了，AM 手里只剩上一次的 labels。于是有两个新问题：

1. **解除载荷还认不认得出是哪个服务的哪个接口？**
2. **`endsAt - startsAt` 还成不成立？** `for: 1m` + `rate[2m]` 是两个不同的滞后源。

答案都在同一个 5xx 脚本里验，不新增等待（复用已有的解除载荷）：J 项看身份，K 项看时长，10 → 12 项。

### 一、`labels` 和 `groupLabels` 是两处，都要看

`labels.application` 是告警自己的标签；`groupLabels` 是 AM 分组时用的那份（`group_by` 是
`[alertname, application, instance]`，这条规则没有 `instance`，所以只有前两个）。适配器取标题用
`groupLabels`，正文的「服务：」用 `labels`——只验一处，另一处空了照样会让群里出现「服务：-」。

所以 J 项两处都断言 `application == yichen-order-service`，另外断言 `uri == /orders` 且**不是
`UNKNOWN`**（同一次故障在网关侧记成 `uri=UNKNOWN`，混进来就会被当成两个接口）。

### 二、K 的基准不能用"打了多久"

第一版拿"实际打 503 的窗口"当基准，容差 120 秒，跑出来：算出 **60 秒**、窗口 **133 秒**，
差 73 秒"通过"。看着还行，其实是自欺——这两个数本来就不同：

- `startsAt` 要等 `for: 1m` 满足后才起算；
- `endsAt` 是 24 个 503（24 × 2.5 秒 = 60 秒）滑出 120 秒窗口那一刻。

两头都不是"你开始打 / 停止打"。能用来独立对照的只有**脚本自己的两次观测**：第一次在 Prometheus
`/api/v1/rules` 里看到它 firing、第一次看到它不再 firing。改成 `|span - (t_gone - t_fired)| ≤ 30`，
实跑：载荷 60 秒、看着它响 60 秒（差 **0 秒**），旁证那轮打了 121 秒流量。

这条也顺带说明了「持续」到底在说什么：它只算真的在响的那段，不是"故障持续了多久"。

### 三、负向副本必须放在 `scripts/` 下

`verify-http5xx-by-uri.py` 起接收端用的是 `os.path.join(os.path.dirname(os.path.abspath(__file__)),
"alert-sink.py")`。把负向副本放到 `/tmp/` 里跑，它去找 `/tmp/alert-sink.py`（不存在），
sink 进程立刻退出，A 项直接红 `接收端 9099 端口起不来`——**第一次跑负向就撞了这个，连着两次**。
和 `verify-alert-rules.sh` 的 `.neg-*.sh` 是同一个坑：靠 `__file__`/`BASH_SOURCE` 定位的脚本，
副本必须放回原目录，跑完立刻删。

### 四、负向：把解除载荷改成"另一个接口、更长的故障"

副本里在 I 项之后改载荷（删 `labels.application`、`uri` 改 `UNKNOWN`、`endsAt` 拉到 `startsAt + 600s`）：
**10/12**，只红 J、K 两项——

```text
✗ J …labels 的 application=None；labels 的 uri='UNKNOWN'；解除载荷里混进了 uri=UNKNOWN…
✗ K 载荷 599 秒，我们看着它响了 60 秒，差 539 秒——这个数不是从载荷算出来的？
```

### 五、实跑

`python3 scripts/verify-http5xx-by-uri.py`：**12/12、约 4 分半**（两轮都过），
K 项两次都是"载荷 60 秒 / 看着响 60 秒"，流量窗口分别是 133 秒和 121 秒。

## 群里看到的那段字，得拿真实载荷翻一遍才算验过

A~K 验的全是 9099 上落盘的**原始 JSON**。可值班的人看到的是适配器翻译出来的那一页：标题里的
`application` 来自 `groupLabels`、正文「服务：」来自 `labels`、「持续」是适配器自己算的。
合成载荷证明不了这一层——它的 `groupLabels` / `annotations` 是按理想形态自己拼的。

所以 L 项把**这一次真实的解除记录原样重放**给 9100 上的适配器（`--dry-run --verbose`），
对渲染出来的那一页断言四件事：

1. 头行是解除页，且带 `application=yichen-order-service`；
2. 头行**不含** `uri=`——`group_by` 是 `[alertname, application, instance]`，`uri` 不该出现在标题里；
3. 正文「服务：yichen-order-service」不是 `服务：-`；
4. 「持续：60 秒（从开始响算起，不含判定等待）」与载荷里 `endsAt - startsAt` 算出来的数一致。

### 一、dry-run 的 HTTP 响应只有 200 个字符

`alert-forward.py` 的 dry-run 分支返回的是 `json.dumps(msg)[:200]`——够验"发的是哪条渠道"，
不够验整页文案。整页只在 `--verbose` 的 stdout 里，所以这里和 `verify-alert-span.py` 一样：
起进程、写日志、从日志里按"页"切（`【` 开头到下一个 `[forward]` 行）。

### 二、`持续` 不一定是 `N 秒`

第一版正则写成 `^持续：(\d+) 秒`，实跑立刻红：

```text
✗ L 正文里没有「持续：N 秒」（实际 ['持续：1 分 15 秒（从开始响算起，不含判定等待）'])
```

75 秒会被渲染成 `1 分 15 秒`。改成和 `verify-alert-span.py` 一样的通用解析（`天/小时/分/秒`
四档求和，且只取 `（` 之前那段），再和载荷算出来的秒数比。

### 三、负向：只抹掉重放用的那份 `application`

副本里在 L 之前把**给适配器的那份**载荷的 `labels.application` 与 `groupLabels.application` 抹掉
（J 仍用原载荷，所以 J 该绿）：

```text
✗ L …标题里没有 application=yichen-order-service：'【告警恢复】共 1 条'；
   正文「服务：」不是 yichen-order-service（labels 没带过去？）
```

12/13，只红 L——正好证明"落盘载荷对"和"群文案对"是两件事。

### 四、实跑

`python3 scripts/verify-http5xx-by-uri.py`：**13/13、约 4 分半**（L 只多花 2 秒：起适配器 + 一次重放），
实页 `【告警恢复】共 1 条 · application=yichen-order-service`，正文 `服务：yichen-order-service`
与 `持续：60 秒（从开始响算起，不含判定等待）`。

## 两个服务一起挂的时候，恢复页里装的是谁

前面十几轮把这条链路一段段走通了，但每一段都只在**一个组**里验。真实值班最常见的形态是
"两个服务一起挂"，这时候两件事才要命：

- 两个服务都宕，是各发一页还是揉成一页？
- 先起一个，解除页里会不会把**还在响的那个**也算成"已恢复"？值班看到「告警恢复」就关单，
  这里错了就是漏单。

`scripts/verify-alert-grouping-resolved.py` 用真规则 `YichenServiceDown` 跑：
同时 `docker stop` order 与 payment → 两边各响一页 → 只 `docker start` order →
验 order 的解除页只装 order、payment 此刻没有任何解除推送 → 再起 payment → 验它也各装各的。
9 项，约 4 分钟。

### 一、`up` 上根本没有 `application`，群标题里是 `application=-`

写脚本前先查了一眼这条规则的真实标签：

```text
order-service:8204   | application= None | 1
payment-service:8205 | application= None | 1
```

`up{job="yichen-services"}` 只有 `job` 和 `instance` 两个身份标签。`group_by` 里的 `application`
对这条规则永远是空的，进 Alertmanager 之后 `groupLabels.application` 缺失 →
群标题渲染成 `application=-`、适配器正文「服务：-」。值班看了不知道该翻哪个服务。

规则里补了 `label_replace`，从 `instance` 反推 `yichen-xxx`（`instance` 是 compose 服务名+端口，
`auth:8200` / `gateway:8088` 这两个不带 `-service` 后缀，所以要套两层）。7 个实例实测都对：

```text
auth:8200 -> yichen-auth            gateway:8088      -> yichen-gateway
order-service:8204 -> yichen-order-service   payment-service:8205 -> yichen-payment-service
user-service:8201 / product-service:8202 / inventory-service:8203 同理
```

`rules_test.yml` 里 `YichenServiceDown` 的 `exp_labels` 同步加了 `application`，
`promtool test rules` 过后才动真环境——不然改完规则、测试还按旧标签断言，promtool 会直接红。

### 二、负向：把规则回退，B 项必然红

把 `expr` 换回 `up{job="yichen-services"} == 0`、HUP、停 user-service，等 84 秒真响，
落盘收到的就是：

```text
groupLabels= {'alertname': 'YichenServiceDown', 'instance': 'user-service:8201'}
alerts[].application= None
```

`groupLabels` 里连 `application` 这个键都没有——B 项（每页 `groupLabels.application` 是真服务名）
必然红。回退完原地写回修复版（`label_replace` 回来了、`health ok`），再跑 `promtool` 确认。

### 三、负向（分组）：`group_by` 收成 `[alertname]`，两页并成一页

`--negative` 模式把 `group_by` 临时改成 `[alertname]`、用两条带 `probe` 标签的探针替代真停机
（30 秒，不动业务服务），结果：

```text
[PASS] 负向符合预期：group_by 收成 [alertname] 后两页并成一页（2 条）、
       groupLabels 里 application 也消失了，A/B/H 会红
```

合并之后 `groupLabels` 里连 `application` 键都没了（两组不共同持有它）——这比"页数从 2 变 1"
更能说明问题：群标题那条 `application=` 是 `group_by` 给的，不是载荷自带的。

### 四、`config.original` 里 `group_by` 是展开的，不是行内数组

第一次跑负向红在"group_by 没生效"：

```text
[FAIL] 负向：group_by 没生效
```

`GET /api/v2/status` 的 `config.original` 是解析后重新序列化的结果，`group_by: [a, b, c]`
会被展开成逐行 `- a` / `- b` / `- c`。按行内数组去比永远不等。改成"读到 `group_by:` 之后
收集连续的 `- xxx` 行"再比。

### 五、写文件和热加载之间有时序，还原也要校验

`finally` 里写回原字节、立刻 `POST /-/reload`，返回 200 —— 但 `config.original` 里还是负向的
`[alertname]`。文件字节是 `diff` 一致的，AM 内存里没换。第一百零九轮在 `git restore` 上踩过
同一类坑，这轮在 `finally` 里又踩了一次。

改成 `apply_and_check(content, want, tries=3)`：写 → reload → 查 `original` → 不等就再来，
最多 3 次。还原那次也走它，失败会打印「group_by 没还原回去，需要人工确认」。

### 六、上一轮的解除通知会补投进这一轮的接收端

前两次实跑都红在 E/F，而且红得莫名其妙：

```text
[FAIL] E yichen-order-service 的解除页只装自己一条 — yichen-order-service 的解除页 0 页
[FAIL] F 还在响的 yichen-payment-service 没有被推成解除 — 收到 1 页解除
```

落盘一看，`receivedAt` 是本次运行的时间、`startsAt` 却是**上一轮**的：

```text
13:13:01 resolved group= yichen-payment-service  startsAt 05:14:23  endsAt 05:15:38
13:19:03 firing   group= yichen-order-service    startsAt 05:18:53
```

两层原因叠在一起：

1. 负向探针投的告警带 `probe` 标签，它们过 `resolve_timeout` 后也会推一页"解除"；
2. 上一轮（或上一次负向）遗留的解除通知，会在接收端刚起来时补投进来——`receivedAt` 很新，
   事件本身是旧的。

修法是给 `pages()` 加两道筛子：`fps`（本次 firing 页里出现过的 fingerprint）与
`since`（本次停服务时刻 - 30 秒，比 `startsAt`）。真实告警的 `startsAt` 一定在停服务之后，
上一轮的一定在之前。加完再跑，落盘就干净了：本次 4 条，`startsAt` 全是同一个 `05:23:38.856Z`。

### 七、实跑

`python3 scripts/verify-alert-grouping-resolved.py`，两轮都是 **9/9**：

```text
PASS 0 两个服务都在 AM 里真响起来了 — 等了 75 秒
PASS A 两个服务同时宕 → 两页（按 application 分成两组）
PASS B 每页 groupLabels.application 是真服务名 — yichen-order-service、yichen-payment-service
PASS C 每页只装自己那条：application/instance 都对得上、不串组
PASS D 只起一个：AM 里它消失、另一个还在 — yichen-payment-service 仍在 1 条里
PASS E yichen-order-service 的解除页只装自己一条，endsAt 是真时间
PASS F 还在响的 yichen-payment-service 没有被推成解除
PASS G yichen-payment-service 的解除页也只装自己一条
PASS H 两个服务各一页触发一页解除，共四页，没有一页装两个服务
```

第二轮落盘的结束时间：order `endsAt 05:24:38.856Z`、payment `05:25:38.856Z`——
先起的那个先解除，两个组互不影响。

### 八、改完规则，先被自己写的守护拦下来

`verify-alert-rules.sh` 第 1 节有一条 lint："每条规则都必须带 application，否则会挤进
`application=""` 那一页"。豁免只认两种写法：`by (application)`，和裸 `up{...}`。

给 `YichenServiceDown` 补 `label_replace` 之后两种都不命中，CI 直接红：

```text
✗ 这些规则的表达式丢了 application：YichenServiceDown：label_replace( label_replace( up{job=...
```

这条 lint 是对的（它确实发现"这条规则的 application 不是从 `by` 来的"），只是判据要跟着口径走：
`label_replace` 的目标标签就是 `application`，表达式里有这个字面量就该算带。
改的时候还有个 bash 坑——这段 python 代码是 `python3 -c '...'` 单引号包着的，
写 `'"application"'` 会当场把代码截断（红在 `File "<string>", line 27`），只能写
`"\x22application\x22"`。

改完 `bash scripts/verify-alert-rules.sh`：**22 通过、0 失败**；顺带跑一遍
`verify-alert-span.py`（它也依赖这条规则真响）**6/6**、AM 配置零残留。

## 该响的时候响了，那不该响的时候呢

前面十几轮验的全是"响起来之后"：标签对不对、分几页、解除页装谁。没有一轮验过
**不该响的时候真的没响**——而告警噪音的源头恰好在这儿：服务重启、发版滚动、一次 GC 卡顿，
容器冻三四十秒又回来，如果 `for: 1m` 没生效（或被人改短、被 pending 的时间骗过去），
值班手机上就是一片"XX 已下线"，人很快就学会无视它。

`scripts/verify-alert-for-window.py` 用同一条规则、同一个服务做两段对照：
**闪断 35 秒（< for）不报，冻够 85 秒（> for）一定报**。6 项，约 4.5 分钟。

### 一、"停 35 秒"不是真的 35 秒——`stop` 会把启动时间算进 `up=0`

第一版用 `docker stop` / `docker start`，第一轮 6/6 通过，第二轮直接红：

```text
✗ C 闪断期间从未 firing — 采到 3 次 firing，firing_at=2026-12-21T06:36:38.856205588Z
✗ D 闪断没惊动接收端 — 收到 3 页：resolved 页 1 条；firing 页 1 条；resolved 页 1 条
```

原因：Spring 服务起回来要 30 秒，`up=0` 的窗口是 **停 35 秒 + 启 30 秒 = 65 秒**，早越过 `for: 1m`。
第一轮没红只是运气好——`start_service()` 那 30 秒是阻塞的，采样盲区正好盖住了 firing。

改成 `docker pause` / `docker unpause`：立即冻结、立即回血（实测 `unpause` 到 health 200 只要 1 秒），
`up=0` 的窗口就等于我们控制的秒数。这条是本轮最值钱的一处——**测"时间窗"的时候，
被测的那段时间必须由脚本说了算**。

### 二、"没收到推送"是最容易假绿的断言

只断言"闪断期间接收端一条都没收到"是没用的：脚本压根没在听、路由配错了、
接收端起的是别人的——都会让这条断言变绿。所以设了三道：

1. 闪断期间**从 Prometheus 采到过 pending**（实测 3~8 次）——证明规则确实匹配到了、
   确实在算，只是没等满；
2. 闪断期间**从未 firing**；
3. 对照组冻 85 秒**必须 firing 且接收端必须收到一页**——证明这套监听是真的通。

少任何一条，"没报警"都可能是假象。

### 三、F 用载荷里的 `startsAt`，不用 Prometheus 的 `activeAt`

两个时间不是一回事：`activeAt` 是 pending 开始的时刻（冻结后十几秒就有了），
载荷里的 `startsAt` 是 `for` 满足之后才起算的（第一百零九/一十一轮实测过）。
拿 `activeAt` 当基准得到"只等了 36 秒"，看着像 `for` 没生效——假红。
F 取落盘载荷的 `startsAt` 跟冻结时刻比，落在 40~130 秒之间才算 `for` 真的等满（实测 87、91 秒）。

### 四、上一轮的解除通知会补投进这一轮

D 项红过一次，收到 `resolved 页 1 条`——那是**上一轮**对照组的解除页，`receivedAt` 是本次运行的时间，
`startsAt` 却是上一轮的。所以 `records_for_us()` 除了看 `receivedAt >= since`，
还要 `startsAt >= since_utc - 30s`。跟第一百一十三轮 `pages()` 的两道筛子同一个道理。

### 五、采到 firing 不等于 AM 推出了，解冻前还得等

对照组改完后 E 红：`firing 采样 1 次、接收端 0 页`。Prometheus 一进入 firing，
脚本就 `unpause` 了——`up` 回 1、告警立刻消失，AM 手里只剩解除通知。
`group_wait: 10s` 那一跳还没走完。所以采样到 firing 之后要**保持冻结**再等最多 60 秒，
直到落盘真的出现 `status=firing` 的页。

### 六、负向：`for` 改成 1s，而不是 10s

`--negative` 把 `YichenServiceDown` 的 `for: 1m` 临时改成 1s（原地写 + HUP + 查
`/api/v1/rules` 的 `duration == 1` 确认生效），照样只冻 35 秒：

```text
[PASS] 负向符合预期：for 收成 1s 后，冻结 35 秒就 firing、接收端收到 1 页 → B/C/D 会红
```

先试过 10s，擦边不响：冻结后第一次 `up=0` 要等抓取超时（10 秒）才记下来，35 秒的窗口里
留给 `for` 的余量本来就不多。负向要的是"一出现就响"，1s 才是干净的对照。
还原同样校验（`duration` 回 60、文件字节 `diff` 一致）。

顺带补了一处静默失败：负向里算"响得有多快"时把字符串 `firing_at` 拿去减时间戳，
`TypeError` 被 `finally` 吞掉，只留下一个"0/0 通过"——`__main__` 里补了 `traceback.print_exc()`。

### 七、实跑

两轮都是 **6/6**：

```text
PASS B 闪断期间规则确实进入过 pending — 采到 3 次 pending（说明规则匹配到了，只是没等满）
PASS C 闪断期间从未 firing — 停 35 秒 < for: 1m
PASS D 闪断没惊动接收端 — 停 35 秒 + 恢复后观察 75 秒，一条都没有
PASS E 对照组真的响了（停满 for 之后） — Prometheus 里 firing、接收端收到 1 页
PASS F startsAt 落在停服务后 40~130 秒（for 真的等了一分钟） — 冻结 91 秒后才开始算
PASS G 收尾：容器在跑 — health 200，up=1.0
```

## 接收端不在的那几十秒，告警去哪了

第一百一十五轮。前面每一轮都默认接收端活着——可它真会死：进程被 kill、发版重建容器、
9099 被别的验证脚本占着。这段窗口里的告警是"等它回来再补给你"还是"投一次就算"，
以前没有任何一条断言能回答。

结论：**Alertmanager 不丢。** 失败的通知进 notification log，按 `group_interval` 重试到成功。
`scripts/verify-alert-delivery-retry.py` 7 项，约 51 秒。

### 一、"失败"要留痕，不能只看"没收到"

最容易写错的判据是"接收端没收到 = 投递失败"。一条被静默丢掉、连重试都没排上的通知，
同样满足"没收到"。真正的证据在 Alertmanager 日志里：

```text
level=WARN msg="Notify attempt failed, will retry later" receiver=local-sink
  integration=webhook[0] attempts=1 err="...connection refused"
```

`will retry later` 才是"它记住了"。所以 C 项断言的是这行日志，不是"AM 里还有这条告警"。

### 二、`--since 6m` 会捞到上一轮的失败

`docker logs --since 6m` 是时间窗口，不是"这一次"。上一轮同名探针的 `Notify attempt failed`
还在窗口里，只按 alertname 匹配就会拿旧日志冒充新的一次。

第二道筛：从日志行抠 `time=2026-12-21T07:49:03.964Z`，必须晚于本次 `POST` 的时刻（容 5 秒）。
`parse_utc()` 要先砍掉纳秒——`2026-12-21T07:47:23.953839053Z` 是 `fromisoformat` 吃不下九位小数的。

### 三、webhook 自己先重试 10 次

实测推完探针 10 秒内就出现 `notify retry canceled after 10 attempts`——webhook 集成内部
带退避打了 10 次（连接拒绝，每次都是秒失败），打完才把失败交回 dispatcher 按 `group_interval`
排下一轮。

这意味着：**接收端一起来就被喂到，可能只是"同一轮快速重试"还没结束**，验的就不是"补投"。
所以推完探针先静默 40 秒（`HOLD_SECONDS`），让内部那轮彻底耗尽，再起接收端。
E 项记录"起好之后多少秒收到"，门槛 100 秒（约三轮 `group_interval`）。

### 四、探针的 alertname 必须分开

`group_by: [alertname, application, instance]` 里没有 `probe` 标签。同一个 alertname 的两次探针
会并进同一个组，上一轮的解除页和这一轮的 firing 挤在一页里，`ours()` 数不清是哪一次。
正向用 `DeliveryRetryProbe`、负向用 `DeliveryRetryProbeNeg`。

顺带：手工 `POST /api/v2/alerts` 不带 `endsAt`，`resolve_timeout: 1m` 一到它自己就 resolved。
不需要清理，也不会一直挂着。

### 五、负向：进程在 ≠ 投得进去

`--negative` 起一个只回 500 的 `BaseHTTPRequestHandler` 占住 9099：端口通、进程活、
Alertmanager 照样失败、照样重试，但落盘永远 0 条。

```text
PASS 负向符合预期：接收端回 500 时，Alertmanager 一直重试、落盘 0 条 — D 会因此判红
```

这条负向专门否掉假判据：如果 D 写成"9099 上有进程 + AM 里没报错"，它就会绿。

### 六、实跑

正向三轮 **7/7**（48~51 秒），负向 **8/8**（1 分 41 秒）：

```text
PASS A 前置：9099 空闲、Alertmanager ready — 接收端此时不在，正是要测的状态
PASS B 接收端不在时推探针，Alertmanager 收下了 — POST 200，/api/v2/alerts 里 1 条
PASS C 投递失败被记下（会重试，不是丢了就算） — msg="Notify attempt failed, will retry later"
PASS F 接收端不在期间没有任何落盘 — ... 里 0 条属于 retry-1797839340 的记录
PASS D 接收端回来之后，那条告警补投到了 — 1 条，最早一条 2026-12-21T15:49:45 status=firing
PASS D2 补投的是当初那条，不是重试时新造的一条 — startsAt 与推入时刻差 1 秒
PASS E 补投延迟在门槛内 — 接收端起好后 -1 秒收到（门槛 100 秒）
```

E 出现负数不是 bug：`receivedAt` 只到秒，而 Alertmanager 恰好在起接收端那一刻重试，
两个时间戳同秒、截断后差 1 秒，所以门槛写成 `-5 <= lag <= 100`。

### 七、一个现场发现：过期页会攒着

本轮开工时 Alertmanager 里挂着一条**一小时前**的失败通知——第一百一十四轮负向把接收端
`kill -9` 之后，那条 `YichenServiceDown` 的解除页一直没投出去，重试到这次接收端起来才成功
（`startsAt 07:06:23`，`endsAt 07:06:53`，送达 15:45:56）。

也就是说：接收端长期不在，过期页会一直攒着，等它回来一次性补投。值班的人可能收到一小时前
的"已恢复"——补投保证不丢，但补偿不了"晚"。这是链路的既有语义，不是 bug；要治就得在
接收端/适配器侧加时效判断，那是另一件事。

## 一个 1 秒就红的断言，等于没有信息

第一百一十六轮。CI run `50754950591` 的 `集成验证 A` 第 31 步「库存回补毒单有人工出口」
1 秒红（08:06:39 → 08:06:40）。前一轮同样的代码是绿的，本地重跑 8/8。

想查的时候卡住了：**job 日志读不到**。匿名 API 只给 run / job / step 的结论与起止时间，
`/actions/jobs/<id>/logs` 一律 `403`。所以"哪条 SQL 失败了"这唯一有用的信息，正好不在手里。

### 一、把诊断写进步骤输出，而不是指望日志

GH Actions 的步骤 stdout 在网页上能看到，job 日志 API 却没有权限——同一份东西两个入口，
只有一个入口对我们开。那就让脚本把要看的都打到 stdout：

```python
def mysql_alive():
    ...  # 最多 20 秒，每秒 SELECT 1
    dump.append("ps: " + compose_out("ps", MYSQL_SERVICE)[:600])
    dump.append("logs: " + compose_out("logs", "--tail", "40", MYSQL_SERVICE)[-1500:])
```

`compose_out()` 用的是 `docker compose ps/logs <service>`，服务名可被 `MYSQL_SERVICE` 覆盖——
负向靠它假装 MySQL 不存在，正向则是 `mysql`。

一个细节：`no such service` 出现时立刻跳出等待。服务名写错的话等 20 秒毫无意义，
只会让负向变慢。

### 二、报错要带语句，不只是 stderr

原来抛 `RuntimeError("SQL 失败: " + stderr)`。1 秒红时看到这行字，仍然不知道是哪一句
（cleanup 的 DELETE？seed 的 INSERT？）。现在：

```text
SQL 失败 [SELECT 1 FROM t_order_typo LIMIT 1;] -> 1 | stderr: ... ERROR 1146 (42S02)
```

语句前 90 字压成一行（`" ".join(statement.split())`，多行 SQL 也能读），返回码和 stderr 都在。
"连不上 / 表不存在 / 语句写错"三类立刻分得开。

### 三、负向两段

`--negative` 不再只跑一遍齐全的用例，而是专门打这两条诊断路径：

```text
[PASS] A0 在 MySQL 不可达时红，并打出 ps / logs：service "mysql-typo" is not running |
       ps: no such service: mysql-typo || logs: no such service: mysql-typo
[PASS] 坏语句的报错带语句头与 stderr：SQL 失败 [SELECT 1 FROM t_order_typo LIMIT 1;] -> 1 |
       stderr: mysql: [Warning] ... ERROR 1146 (42S02) at line 1: Table 'yichen_order.t_order_t
```

第一条用不存在的服务名，第二条用不存在的表名。两条都绿，才说明下次真红的时候
我们手里有东西可看。

### 四、结论的边界

根因没定死。1 秒的时长最像 `docker compose exec` 那一刻没能进容器（compose 会说
`service "mysql" is not running`），而上一秒上一步刚用过它。拿不到日志，就只能到这儿。
能做的是把下一次变成"可查"：A0 会等 20 秒（瞬时抖动大概率自愈），真不愈也会把
`ps` 与 `logs --tail 40` 带到步骤输出里。

## 群里那句「开始于」，是几点

第一百一十七轮。文案里唯一一个**从载荷直接抄来**的字段就是它，实测抄的是 UTC：

```text
[forward] 17:20:56 收到 firing 1 条
开始于：2026-12-21T07:06:23
```

`startsAt` 是 `2026-12-21T07:06:23.856Z`，代码写了 `[:19]`，于是 Z 被截掉、时区没了。
同一页的日志行是本地时间，两个时钟差 8 小时。`scripts/verify-alert-time-format.py` 7 项、15 秒。

### 一、时区不能跟进程走

最省事的写法是 `parsed.astimezone()`。它在**本机**（CST）是对的，在 **CI runner**（UTC）
上就把 15:06 又写回 07:06——本地绿、线上错。

这是本轮最值钱的一条：断言必须能区分"换算过"和"碰巧本地时区帮了忙"。所以 F 项单独起一次
`TZ=UTC` 的进程，要求输出**不变**：

```text
[PASS] F 进程时区是 UTC 时输出不变 — 仍是 2026-12-21 15:06:23——时区写死，不跟进程走
```

实现用 `timezone(timedelta(hours=ALERT_TZ_OFFSET))`（默认 8），不读系统时区。

### 二、`_parse_ts()` 给的是 naive datetime

它只吃前 19 个字符（为了容忍纳秒），所以返回的 datetime 没有 tzinfo。直接 `astimezone()`
等于"当成当地时间"，必须先 `replace(tzinfo=timezone.utc)` 标成 UTC 再转。

一个相关的选择：解析失败时不隐藏、不猜——写成 `开始于：not-a-time（时区未识别）`，
保留原串并让人看出"这行没换算过"。

### 三、换时区不许动「持续」

`持续` 是 `endsAt - startsAt`，两端都是 UTC，差值与时区无关。E 项把两件事一起钉：
恢复页的时间要对，`持续：1 分 30 秒` 也要一字不差——改一个渲染顺手改坏另一个，
是这类改动最常见的副作用。

### 四、反证

把实现临时退回 `parsed.astimezone()` 再跑：

```text
[FAIL] C 时刻不对 — 期望含 2026-12-21 15:06:23，读到 2026-12-21 07:06:23（北京时间）
[FAIL] E 恢复页不对 — 时间=2026-12-21 07:06:23（北京时间） 持续在不在=True
[FAIL] F 跟着进程时区漂了 — TZ=UTC 时读到 2026-12-21 07:06:23
==== 结果：4/7 通过 ====
```

还原后 7/7。G 项是纯函数的负向：把旧格式 `2026-12-21T07:06:23` 喂给判据，
必须 B/C/D 三项全不满足——证明判据不是恒真。

## `--max-chars 300`，为什么发出去 665 个字

第一百一十八轮。`--max-chars` 写的是"单条消息的字符预算"，钉钉校验的也是整条消息。
实测 `--max-chars 300` 发出去 665——因为预算只算了**告警块**，头行和尾行在账外。

### 一、账外的那两行，长度是上游决定的

头行 = `【告警触发】共 N 条 · <分组标签>`。分组标签来自 Alertmanager 的 `group_by`，
渲染规则是"每个 key 取 40 字、不限个数"。8 个长标签拼起来就是 400 多字，
而 `group_by` 我们改不了——只能在渲染侧封顶：

```python
if len(tag) > TAG_MAX_CHARS:            # 默认 120
    tag = tag[:TAG_MAX_CHARS - 1].rstrip(" ·") + "…"   # 省略号也占一个字
```

尾行是 `…还有 M 条未展开（本页共 N 条）`，它的长度取决于 M——而 M 又取决于装了几块，
是个循环依赖。按最坏情况预留 60 字（实测最长 34），最后用 `compose()` 兜一次底。

### 二、单条超预算，不该变成空页

旧行为：第一条按块算就超，直接 `return parts(空), hidden=全部`。于是页面长这样：

```text
【告警触发】共 1 条

…还有 1 条未展开（本页共 1 条）
```

一次推送、零信息，还自相矛盾。现在 `trim_block()` 整行整行地留，末尾标 `…（已截断）`：

```text
【告警触发】共 1 条

🔴 YichenServiceDown
实例：order-service:8204　服务：yichen-order-service
概要：超长
…（已截断）
```

连一行都放不下时（预算 80），尾行改成「字符预算不足，本页只报条数」，不再说
"还有 1 条未展开（本页共 1 条）"。

### 三、为什么把预算压到 300

真实预算是 4500，超一点看不出来。压到 300 等于把误差放大十倍：一处没算进去，
就是 300 对 665 这种一眼能看出的差。同理，`--max-chars 80` 用来测"极端小预算也不能超"。

### 四、反证

把 `reserve` 临时改回 0（旧口径）：

```text
[FAIL] B 整页超预算 — 420 > 300（旧实现这里会是 665 左右）
[FAIL] F 尾行对不上 — 页面里找不到「还有 1 条未展开（本页共 2 条）」
[FAIL] G 预算 80 时超了 — 85 字
==== 结果：5/8 通过 ====
```

还原后 8/8。同时回归了既有的 15 项适配器断言（含"100 条不顶穿 5000 字符"）与
第一百一十七轮的 7 项时区断言，都还是全绿——改渲染最容易顺手改坏别处。

## 配了两个渠道，为什么钉钉一条也没收到

先说这条链路上一段已经成立的事实：Alertmanager 只在**拿到非 2xx** 时才认为投递失败并重试
（见《接收端不在的那几十秒，告警去哪了》）。那么适配器 `alert-forward.py` 回什么，就是
"告警能不能活到人眼前"的唯一开关。

### 两个坑

**坑一：`deliver()` 每个分支都 `return`。** 飞书分支结尾 `return "feishu", ...`，钉钉分支
在它后面，配了两个渠道时永远走不到。启动日志和 `GET /` 却都照实报两个——所以"看起来配好了"
这件事本身不可信。

验证方式很直白：起两个假机器人，各记自己收到的 POST，适配器两个都配上，推一页。

```
飞书侧收到 1 条；钉钉侧收到 0 条
[forward] 监听 :9100，渠道 feishu, dingtalk
[forward] 已投递 feishu: HTTP 200 {"code":0}
```

**坑二：只看 HTTP 码，不看业务码。** `urllib` 的 `urlopen` 对非 2xx 抛 `HTTPError`，所以
HTTP 层失败天然会被 `except` 抓住——但群机器人的业务失败**几乎都是 200**：

| 场景 | HTTP | body |
| --- | --- | --- |
| 飞书签名错 | 200 | `{"code":19021,"msg":"sign match fail"}` |
| 飞书 webhook 被删 | 200 | `{"code":19001}` |
| 钉钉群被限流 | 200 | `{"errcode":130101,"errmsg":"send too fast"}` |
| 钉钉关键词不匹配 | 200 | `{"errcode":310000}` |

实测签名错的情形：

```
飞书回 200 但 code=19021（签名错）→ 适配器回 200
[forward] 已投递 feishu: HTTP 200 {"code":19021,"msg":"sign match fail"}
```

日志里白纸黑字写着 `sign match fail`，判据却是"成功"。AM 于是把它从 notification log 里
划掉，`repeat_interval: 1h` 之内不再试——这一小时内所有告警静默消失，而且是**最难查的那种
消失**：AM 说它投了，适配器说它投了，群里没有。

### 改完之后的样子

`deliver()` 变成"收集所有配置的渠道 → 逐个发 → 汇总"：

```python
targets = [("feishu", ...), ("dingtalk", ...)]   # 配几个装几个
for name, url, msg in targets:
    code, body = post_json(signed_url(name, url), msg)   # 非 2xx 抛异常 → failed
    if channel_ok(name, body): done.append(name)         # 2xx 再看业务码
    else: failed.append(...)
if failed:
    raise DeliveryError("；".join(failed) + "（已成功：" + ... + "）")
```

`channel_ok` 的判定表要背下来：

- 飞书：`code` 或 `StatusCode` 是 `"0"` → 成功；字段不存在 → 成功
- 钉钉：`errcode` 是 `"0"` → 成功；字段不存在 → 成功
- body 不是 JSON（老机器人回纯文本 `ok`）→ 成功

最后一条是刻意的：**判别函数宁可漏判，不可误判**。误判会让 AM 无限重试一条其实已经发出去
的页，把群刷爆；漏判只回到"原来那样"。

### 九项怎么验

`scripts/verify-alert-forward-delivery.py`（9 项，本地 5.6 秒）。核心部件是一个可配响应
的假机器人：`Bot(port, code, body)`，把收到的请求体存进 `hits`。`run_case(...)` 一次起一对
机器人 + 一个适配器，推一页，读完数据全拆。

| 项 | 输入 | 期望 |
| --- | --- | --- |
| A | 两个渠道都健康 | 200，两侧各 1 条，`delivered=feishu,dingtalk` |
| B | 同上 | 飞书 `msg_type=text`、钉钉 `msgtype=markdown`，正文都含告警名 + `order-service:8204` |
| C | 飞书 200 + `code=19021` | 502，错误里有 `19021` |
| D | 钉钉 200 + `errcode=130101` | 502，错误里有 `130101` |
| E | 飞书 500 | 502 |
| F | 飞书 200 正常、钉钉 500 | 502，错误里有 `已成功：feishu`，且飞书侧确实收到 1 条 |
| G | 飞书回纯文本 `ok` | 200（不许判红） |
| H | `--dry-run` 双渠道 | 200，两侧 0 条，`delivered` 仍报两个 |
| I | 纯函数 | 3 个拒收体判 False、4 个成功体判 True |

F 项是这个脚本的真正目的：它把"部分失败"这个中间态钉住——**回 502、但要说清楚谁已经收到
了**。AM 会重试，飞书会重复收到一页，这是已知代价，写在 CHANGELOG 的取舍段里。

### 反证

| 改法 | 结果 | 红了哪几项 |
| --- | --- | --- |
| `channel_ok` 开头 `return True`（= 旧实现只看 2xx） | 6/9 | C、D、I |
| `deliver()` 里 `targets = targets[:1]`（= 旧实现只发第一个） | 4/9 | A、B、F、H |
| 还原 | 9/9 | — |

两段反证分别复刻了旧实现的两个特征，所以"9/9 通过"不是靠断言宽松换来的。

同时回归了共享同一份投递/渲染的三套：`verify-alert-forward.py` 15/15、
`verify-alert-time-format.py` 7/7、`verify-alert-message-budget.py` 8/8。

### 怎么跑

```bash
python3 scripts/verify-alert-forward-delivery.py
```

要 9110（适配器）、9210（飞书假机器人）、9211（钉钉假机器人）三个端口空闲；端口被占时脚本
第一行就说出来、直接退出，不会自己去杀别人的进程。不需要 Docker、不需要 AM、不动任何容器。

CI 里排在「一条消息到底多长」之后，`timeout-minutes: 3`（本地 5.6 秒，CI 约 4~5 秒）。

## 同一页会被推十几次，群为什么没被刷爆

### 先把"重推"这件事坐实

上一节（《配了两个渠道，为什么钉钉一条也没收到》）定下"部分失败回 502"。而 502 的后果，在
《接收端不在的那几十秒，告警去哪了》里已经量过：

- webhook 集成内部先带退避重试 **10 次**（10 秒内打完），全失败才报 `Notify attempt failed, will retry later`；
- 之后按 `group_interval`（30 秒）继续补投，直到拿到 2xx。

也就是说"部分失败"（飞书成、钉钉 500）会让飞书陪着被推 10 次以上。实测连推 3 次：

```
同一页推 3 次 → 飞书 3 条；钉钉 3 条
```

一个真实的 3 节点告警、重复 10 次 = 群里 30 条。这不是理论风险。

### 去重的三条硬约束

**一、只记成功。** 失败那次一旦留痕，下一次重试就被自己挡住：

```python
if channel_ok(name, body):
    done.append(name)
    dedupe_remember(key)      # ← 只有这一条路径会记账
```

反证时把 `dedupe_remember` 提到判断之前 → G 项立刻红（9/11），因为业务码失败的那次把页面
标成了"已发"，重试被跳过，告警真丢了。

**二、按渠道分开记。** 指纹里带 channel 前缀：

```python
raw = channel + "\x1f" + "\x1f".join(sorted(parts))
```

去掉前缀 → 4/10（F、G、J 红）。表现是飞书成功之后钉钉也被判成"已发"，那一页永远到不了钉钉。

**三、指纹只看 (状态, alertname, startsAt)。**

- 不算 annotations：AM 在重推之间会补 `endsAt`、resolved 说明之类，算进去就永远命中不了；
- 不看顺序：AM 重推时 `alerts` 的顺序不保证稳定，E 项就是拿两条告警颠倒顺序来验的；
- 要算 status：`firing` 与 `resolved` 是两页，不能互相顶掉。

### 一个自己挖的坑：算指纹把整批弄成 502

去重加完，先跑既有 15 项，`K 坏条目不拖垮整批` 红：

```
[FAIL] K 坏条目不拖垮整批 — 适配器回了 HTTP 502（整批被一条坏数据拖死）
```

`alerts` 数组里被塞了一个字符串条目（模拟上游中间件改坏），`alert.get("labels")` 抛
`AttributeError`；而算指纹在 `try` 之外，一抛就是整批 502——**正是 K 项要防的那件事**。
修法是：

```python
for alert in alert_list(payload):
    if not isinstance(alert, dict):
        continue
    labels = alert.get("labels")
    if not isinstance(labels, dict):
        labels = {}
```

新脚本因此多了 K 项，专门钉这一条。反证里去掉非 dict 保护，两边同时红（10/11 与 14/15）——
新断言和老断言从两个方向指同一个缺陷，这类重合比任何单项都可信。

### 十一项怎么跑

```bash
python3 scripts/verify-alert-forward-dedupe.py
```

要 9120（适配器）、9220（飞书假机器人）、9221（钉钉假机器人）空闲；不动 Docker、不动 AM。
本地 3.3 秒，CI 里给 `timeout-minutes: 2`。

假机器人的 `code`/`body` 可以在运行中改（`bot.fix(500, "boom")`），所以 F、G 两项能模拟
"这台机器刚才坏了、现在好了"，而不必重启适配器——重启会把去重表清空，反而验不出来。

### 怎么判断它真的在生效

`GET /` 现在会报 `dedupeTtl`，跳过时响应体带 `skipped`：

```
{"delivered": "feishu,dingtalk", "result": "HTTP 200 业务码 0（跳过重复：feishu,dingtalk）",
 "skipped": "feishu,dingtalk"}
```

日志里同时有一行 `跳过 feishu：同一页 300 秒内已投递成功过`。调 `--dedupe-ttl 0` 可以关掉，
启动日志会写「未开去重」——生产上要临时确认"到底是不是去重挡的"，这个开关比翻日志快。

## 重启一下就忘了发过什么

### 先把"会撞"这件事量出来

第一百二十轮的去重表在进程内存里。收尾时量了一下：

```
进程 1：推同一页 2 次   → 飞书 1 条（第 2 次被跳）
杀掉重启：再推同一页    → 飞书 2 条
```

内存表一重启就空，而 Alertmanager 的重试队列不重启。`group_interval` 30 秒一次补投，适配器
只要在那 30 秒里重启过一次（改参数、机器重启、OOM），正在重试的那页就会再发一遍。

### 落盘的四个决定

**一、默认不落盘。** `--dedupe-file` 不填就还是纯内存。理由是这个文件的价值取决于部署形态：
单机脚本跑着，写文件有用；跑在只读容器里，写文件反而会天天打 warn。

**二、坏文件当空表。** 读到一半的文件、权限不对、目录不存在——全部 `except OSError` 后返回
空字典。这文件只用来少发几条重复消息，**没有任何理由让它把进程拦在启动之外**：

```python
def dedupe_load(path, ttl, now=None):
    ...
    except OSError:
        pass
    return kept
```

**三、启动压缩，运行期只追加。** 每次成功写一行，运行期不做任何重写成——重写要读全量、
要处理并发，收益只是文件小一点。而启动时顺手压一次，文件大小就永远约等于"有效键数"：

```python
tmp = path + ".tmp"
... 写 tmp ...
os.replace(tmp, path)          # 原子替换，不会留下写了一半的整文件
```

**四、追加失败不影响投递。** `dedupe_remember` 里 append 的异常只 `print` 到 stderr：

```python
except OSError as exc:  # 落盘失败只丢"跨重启"这一层，别把投递拖下水
```

这条被 H 项钉住：`--dedupe-file /不存在/x.jsonl` 时两次推送都回 200、进程内去重仍然生效、
日志里有一行 `去重文件写回失败`。

### 为什么不选 SQLite

只有一个读者一个写者、只按 TTL 判读、单机单进程。SQLite 要多一层依赖、多一个 WAL 目录、
多一种"数据库被锁"的失败模式，换不到任何东西。真要跨机去重，那是另一个问题（得有个共享
存储，且要处理时钟），不该塞进这个脚本。

### 十项怎么跑

```bash
python3 scripts/verify-alert-forward-dedupe-restart.py
```

要 9130（适配器）、9230（假机器人）空闲；**会真的 kill 进程再拉起来**，这就是它和
`verify-alert-forward-dedupe.py` 的区别：那个验的是进程内逻辑，这个验的是"进程没了之后还记不记得"。
本地 4.7 秒，CI 给 `timeout-minutes: 2`。

### D 项才是锚

只验"A 跨重启不重发"是不够的——任何"永远不去重"的实现也能过 A（因为根本不发）。所以要有 D：
不配 `--dedupe-file` 时必须重发（1→2）。两条一起，才证明 A 的通过来自那个文件，而不是来自
某个更粗暴的吞消息逻辑。

### 反证表

| 改法 | 结果 |
| --- | --- |
| 启动不读文件 | 4/10（A、B、C、E、F、I） |
| 成功也不落盘 | 7/10（A、B、C） |
| 加载时不过滤过期 | 8/10（E、I） |
| 还原 | 10/10 |

"成功也不落盘"只红三项，因为启动压缩仍会写文件、只是内容为空——这也说明那些"顺手看一眼
文件行数"的断言（`lines_after_first == 1`）不是装饰。

## 监控脚本自己崩了，谁来报

### 先承认一件事：CI 上那次红，我们看不到它的日志

第一百二十一轮的 CI 在步骤 27「告警分组」红了，29 秒退出（平时 199 秒）。job 日志匿名取不到
（403），artifact 里只有容器日志，没有脚本自己的 stdout。所以那一次唯一的证据是**耗时**。

结论先写在这：**能拿到 stdout 之前，任何"复现不出来所以是偶发"的说法都是猜。** 这一轮做四件事，
其中一件就是让 stdout 进 artifact。

### 三处会让脚本自己崩的地方

一、**读到半行**。sink 是一个进程写，脚本是另一个进程读，大载荷分几次 `write` 时最后一行可能
只有半条 JSON：

```text
崩了: JSONDecodeError Expecting ',' delimiter: line 1 column 71 (char 70)
```

`29 秒 + 没有结果行` 正是这个样子：A、B 都过了，C 判页数时撞上 sink 写一半。

二、**起不来却不说为什么**。`ensure_sink()` 原来把子进程 stderr 送进 `/dev/null`，失败只剩
一句"端口被别的进程占着？"，而且只等一轮 10 秒。

三、**探针名固定**。AM 对同组同标签的告警在 `repeat_interval: 1h` 内只通知一次，探针名写死
`case-b` 的话，同一个 AM 上跑第二遍 B/C/D 全部收不到页。实测撞过：5/6，B 报 `0 页，首页 0 条`。

### 四处改法

| 位置 | 改法 |
| --- | --- |
| `load_records()` | 坏行 `continue`。半行不是错误数据，是"还没写完" |
| `ensure_sink(rounds=3)` | 清自家孤儿 → stderr 落文件 → 失败打尾部两行 → 最多三轮 |
| `sink_procs()` | 只认"python 起 + `--port` 后面恰好跟着这个端口" |
| `guarded()` | 任何异常都打 traceback，仍然输出结果行，退出码 1 |

`sink_procs()` 的判定为什么这么严：第一版按子串认，把跑脚本的那条
`bash -c "... alert-sink.py --port 9099 ..."` 也认成了孤儿，**把自己的父 shell 杀了**。
退出码 137，脚本在下一条命令里才东窗事发——一条"防御性"的代码差点变成事故。

### 四组实验，都在本地能跑

```bash
# 一、自家孤儿占着 9099：应当清掉它、然后 6/6
python3 scripts/alert-sink.py --port 9099 --out /tmp/orphan.jsonl &
python3 scripts/verify-alert-grouping.py

# 二、紧接着再跑一遍（同一个 AM）：探针名带 pid 之后仍然 6/6
python3 scripts/verify-alert-grouping.py

# 三、别人的进程占着 9099：5 秒失败，并报出占用者
python3 -m http.server 9099 &
python3 scripts/verify-alert-grouping.py

# 四、AM 不可达：traceback + 结果行，退出码 1
AM=http://127.0.0.1:1 python3 scripts/verify-alert-grouping.py
```

实测：

| 场景 | 结果 |
| --- | --- |
| 自家孤儿 | 清掉 pid 42885，6/6，79.9 秒 |
| 立刻再跑一遍 | 6/6，91.9 秒 |
| 别人占着 | 5.0 秒，`占着它的是 pid 65301 python3 -m http.server 9099`，退出 1 |
| AM 不可达 | traceback + `Z 脚本未预期异常`，1/2，退出 1 |
| 落盘混一行半行 | `load_records()` 读到 1 条，不崩 |

### 半行那一条怎么单独验

不用等真并发，造一行截断的 JSON 读一遍就够：

```python
import importlib.util
spec = importlib.util.spec_from_file_location("g", "scripts/verify-alert-grouping.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.SINK_OUT = "/tmp/half.jsonl"
print(len(m.load_records()))
```

文件里一行完整 + 一行截断，应当只读到 1 条。把 `except ValueError: continue` 去掉，
同一份文件立刻 `JSONDecodeError`——这就是反证。

### 顺手把 stdout 留进 artifact

`build.yml` 里这一步与「重启之后还记不记得」都改成 `2>&1 | tee /tmp/logs/...`，失败时随
`container-logs-ops` 一起上传。下一次再红，至少能看到它崩在哪一项，而不是只数秒数。


## 改配置把告警通道改哑了，谁看得出来

### 为什么这条要单独验

改 `alertmanager.yml` 有两种失败方式，都不是"报错"这种显眼的失败：

1. reload 被拒，旧配置继续跑——**看起来一切正常**，只是你改的东西没生效；
2. 坏文件留在磁盘上，容器下次重启**起不来**——那时所有告警通道一起断。

第 2 条是真正危险的：`alertmanager.yml` 是 `:ro` 单文件挂载，容器重启就读它。所以这个脚本
做完实验一定要把文件按字节还原，并且**先备份**。

### 六项怎么分工

| 项 | 判据 |
| --- | --- |
| A | 文件 sha + `/api/v2/status` 的 `config.original`（规范化后的生效配置） |
| B | `/-/reload` 非 2xx，正文含 `failed to reload config` |
| C | `config.original` 与基线逐字相同 |
| D | 坏配置下 AM 仍能收告警（探针经 `local-sink` 落到 :9099） |
| E | 还原后 reload 200，生效配置仍是 Baseline |
| F | 文件字节与备份一致 |

C 项是这一轮的核心：**"旧配置还在跑"要靠 AM 自己说，不能靠"文件没变"**。文件是 3087 字节
（带注释），生效配置是 1384 字符（规范化），拿文件比会永远不等。

### 自己会不会踩到的两个坑

一、`POST /api/v2/alerts` 要的是数组：

```bash
curl -X POST :9093/api/v2/alerts -d '[{"labels":{"alertname":"X","severity":"warning"},
  "startsAt":"...","endsAt":"..."}]'
```

写成 `{"alerts": [...]}` 会回 400 `cannot unmarshal object into Go value of type
models.PostableAlerts`。

二、探针标签里必须有每次都不同的东西（这里用 `run` 带 pid），否则同一个 AM 上 1 小时内
第二遍会被 `repeat_interval` 吃掉，D 项红得莫名其妙。

### 跑法

```bash
python3 scripts/verify-alertmanager-config-guard.py
```

要 Alertmanager 9093 在跑、9099 空闲。本地 3 秒（第一次跑 11~23 秒，因为组是新建的、
要等 `group_wait`；之后同一组已存在，追加告警直接按 `group_interval` 推）。

### 反证

| 改法 | 结果 |
| --- | --- |
| reload 没发（拿 status 冒充） | 5/6，B 红 |
| 拿文件当生效配置 | 5/6，C 红 |
| payload 写成 `{"alerts":[...]}` | 5/6，D 红 |


## 第 8 个服务上线，application 会不会变空

### 为什么这是个结构问题

`YichenServiceDown` 的 `application` 是 `label_replace` 按服务名正则补的，而 targets 在另一个
文件里。两份清单都是"人写的枚举"，就一定会有一次只改了一边。

后果不是少一条告警，是这条告警的 `application` 变成空：`group_by` 里那个键恒空，
群标题「application=-」，正文「服务：-」。

### 五项

```bash
python3 scripts/verify-alert-label-coverage.py
```

只读，0.3 秒。要 Prometheus 9090（E 项查一条即时向量）；`--prometheus` / `--rules` 可以指向
副本，反证就是这么做的。

| 项 | 判据 |
| --- | --- |
| A | targets 解析出来了，打印成 `服务:端口` |
| B | 映射对解析出来了，打印正则 |
| C | 两个服务名集合完全相同 |
| D | 逐个 target 模拟：`yichen-<服务名>`、非空、不等于 instance |
| E | 线上 instance 集合与 targets 一致 |

E 项抓的是另一类事故：改了 `prometheus.yml` 但没 `kill -HUP`（或没重启），配置文件和实际
在跑的对不上——这时候讨论 label_replace 对不对都没意义。

### 反证怎么做

```bash
# 1. targets 多一个服务：C、D、E 都该红
cp deploy/prometheus/prometheus.yml /tmp/prom-add.yml
# 在 payment-service:8205 后面加一行 report-service:8206
python3 scripts/verify-alert-label-coverage.py --prometheus /tmp/prom-add.yml

# 2. 正则漏掉 gateway：C、D 该红，且 D 会指出"只有一个服务是空的"
cp deploy/prometheus/rules.yml /tmp/rules-drop.yml
# 把 (auth|gateway):.* 改成 (auth:.*)
python3 scripts/verify-alert-label-coverage.py --rules /tmp/rules-drop.yml

# 3. 模板少了前缀：只有 D 红
cp deploy/prometheus/rules.yml /tmp/rules-notpl.yml
# 把 "yichen-$1" 改成 "$1"
python3 scripts/verify-alert-label-coverage.py --rules /tmp/rules-notpl.yml
```

第二组的意义：**部分命中比全空更阴**。7 个服务里 6 个补对了、1 个是空的，翻配置时很容易
以为改对了——D 会把那一个点名。

## 规则写了，不等于测过

`promtool test rules` 只跑"测试文件里写了什么"，不会告诉你哪条规则没人管。
`scripts/verify-alert-rule-test-coverage.py` 把两头绑起来（5 项，6 秒）：

| 项 | 查什么 |
| --- | --- |
| A1/A2/A3 | 规则清单解析、无重名、命名前缀统一 |
| B1 | 用例里的 `alertname` 都真实存在（规则改名后测试还指着旧名会红） |
| C1 | 每条规则至少被一个 `alert_rule_test` 引用 |
| D1 | 每条规则至少两处断言（既测触发也测不触发） |
| E1 | 在 prometheus 容器里 `promtool test rules` 真跑一遍 |

### 它抓到的真问题

`YichenQueryJobPausedLong` 的 `expr` 是 `> 3600`（开区间），但只有一个"涨到 3700 会响"的用例，
从来没有用例证明"停在 3600 不响"。于是补了 11b 块：

```bash
# 恒为 3600 秒 → eval_time 8m → exp_alerts: []
```

### 反证

```bash
# 1) 删掉 11b 边界块 → D1 红
# 2) 删掉 YichenJvmHeapHigh 的全部用例块 → C1 红（D1 连带）
# 3) alertname 拼错成 YichenRateLimitd → B1 + E1 红
# 4) 规则 > 3600 改成 >= 3600 → 只有 E1 红
```

第 4 条是关键：静态检查全绿，只有真跑才看得出"1 小时整也开始报警了"。
所以 D 项管"有没有人测"，E 项管"测得对不对"，缺一不可。

### 两个坑

- `docker cp` 落进容器是 `root:root 0600`，prometheus 用户读不了，
  报 `open ...: permission denied`，必须 `chmod -R a+r`。
- `rule_files: rules.yml` 是相对测试文件目录的路径，两份文件要放进容器同一个临时目录。

## 接收端只涨不跌，先撑死的是它自己

`scripts/alert-sink.py` 的落盘从第 21 轮起就是"只追加"。本地跑几天之后 `/tmp` 写满，
先挂的是接收端本身，而 Alertmanager 的重试还在继续——重试窗口一过，那条告警才真的丢了。
所以它现在带 `--max-bytes`（默认 8MB）和 `--keep`（默认 1 份历史）。

`scripts/verify-alert-sink-rotate.py`（6 项，2 秒，自己起 sink，不碰容器）：

| 项 | 查什么 |
| --- | --- |
| A1/A2/A3 | 默认 8MB / 1 份；`--max-bytes 0` 明确关闭 |
| B1/B2 | 到上限滚成 `.1`，单文件不超上限 |
| C1/C2 | 分片行数之和 == 发出条数，每行都是完整 JSON |
| D1 | `--keep 1` 时只有 `.1`，不会长出 `.2` |
| E1/E2 | 轮转后 GET 仍指同一个 out，新记录进当前文件 |
| F1 | 20 个并发 POST，没有半行 |

### 反证

```bash
# 1) 去掉上限判断        → 3 项红（单文件涨到 6670 字节，永远不滚）
# 2) 轮转时直接清空      → 4 项红（30 条只剩 3 行）
# 3) keep = max(keep, 3) → 只有 D1 红（--keep 1 长出 .2 .3）
```

第 3 条不丢数据、不超上限，只是"多留了几份"，只有专门盯份数的那一项抓得住。

### 一个被排除的方案

同一轮试过 `inhibit_rules`（宕机时抑制同服务派生告警）。实测生效（`status.state=suppressed`
+ `inhibitedBy`，源头 resolve 后自动 `active` 并补发），但没留：收益只有一条 5xx，
而 `equal` 写错一个键就会把一个服务的问题静音成"没问题"。结论记在 CHANGELOG，
配置未改。

## 报警要 100 秒才到群里，这 100 秒花在哪

`scripts/verify-alert-latency-budget.py`（6 项，约 2 分 20 秒）真把 user-service
`docker pause` 掉，按秒轮询三个观测点，把链路拆成四段量出来：

| 段 | 实测 | 配置 |
| --- | --- | --- |
| 停 → `up=0` 可见 | +20.4s | `scrape_interval: 15s` |
| `up=0` → AM firing | +73.2s | `for: 1m` + `evaluation_interval: 15s` |
| AM firing → 落盘 | +9.8s | `group_wait: 10s` |
| 端到端 | 103.5s | 硬上限 150s |
| 恢复 → AM 消失 | +5.1s | `resolve_timeout: 1m` |
| 恢复 → 落盘 resolved | +24.8s | 同上 + `group_interval` |

结论：100 秒里 60 秒是 `for`、15 秒是抓取、10 秒是攒一页，适配器毫秒级。

### 为什么必须有绝对上限

所有段的上限若都从配置读，`for: 5m` 时账本会**跟着变慢并自洽**——全绿，但人还是要等五分钟。
所以另有 `E2E_BUDGET = 150`：C 取 `min(for+eval+40, 150)`，D/F2 用剩余预算，耗尽即判红。

### 反证

```bash
# for: 1m → for: 5m，原地写 + docker exec ... kill -HUP 1
# → A/C/D/E/F2 五项红，3 分钟收工（还原后 6/6）
```

### 一个把假红和假绿同时造出来的判据

首版用 `status.state == "firing"` 判"还在响"。AM v2 只有
`unprocessed / active / suppressed`，没有 `firing`：

- C 项超时判红（像是链路慢）；
- F1 因为"查不到"→ `+0.0s` 假通过。

改成 `state == "active"` 且 `endsAt` 不在过去之后，两边同时正常。

## 规则写得贵，告警就来得晚

127 的账本漏了一段：Prometheus 自己算规则也要时间，且是按 group 串行算的。
一条贵的 `expr` 会推迟下一轮评估，`for` 的计时起点跟着推，账本上算的 100 秒就不作数。

`scripts/verify-alert-eval-cost.py`（5 项，0.2 秒，只读）：

| 项 | 查什么 |
| --- | --- |
| A1/A2 | 运行中组名、每组规则数与 `rules.yml` 一致（顺带抓"改完没 reload"） |
| B | 每组 ≤ 50ms |
| C | 最贵组单条均 ≤ 15ms |
| D1/D2 | 合计 ≤ 100ms，且 ≤ 评估周期 5% |
| E1/E2 | `/metrics` 的 `last_duration_seconds` 与 API 的 `evaluationTime` 口径一致 |

现状：6 组 19 条合计 5.06ms，占 15s 周期的 0.034%。

### 反证

```bash
# 1) 塞 5 条 sum by (__name__, instance, job) (count_over_time({__name__=~".+"}[1d]))
#    → 组 348.92ms / 单条均 69.78ms / 合计 352.77ms，B/C/D1 红；D2 仍绿（2.352%）
# 2) 往已有组加一条规则但不 kill -HUP
#    → A2 红：运行态 2 条、配置 3 条
```

第 1 组里 D2 绿而 D1 红是有意的：352ms 对 15 秒周期还能忍，但"一次评估几十毫秒内算完"
已经不成立了——两种阈值看的是不同的事。


## 一次故障，群里到底响几条

127/128 算的都是"一条"告警的账。真实故障是几十条一起冒。
`scripts/verify-alert-storm.py`（9 项，约 40 秒）往 Alertmanager 里塞三十条，数群里响几声：

| 分组 | 组数 | 落盘 | 消息 | 内容 |
| --- | --- | --- | --- | --- |
| 三键都不同 | 30 | 30 次 | 30 条（10.1s 到首条） | 每条一个告警 |
| 三键全相同 | 1 | 1 次 | 1 条 | 4012 字符、展开 20 条、10 条只留一句 |

脚本自己起 9099（接收端）与 9100（适配器 dry-run），用临时 instance 名
（`storm-<run>-N:端口`）保证每组都是新组，不去碰真实服务那 7 个组的通知节奏；
跑完把这批告警主动 resolve，不留 600 秒后自己过期的尾巴。

### 反证

```bash
# 1) group_by 从三键收紧成 [alertname]（改 alertmanager.yml + POST /-/reload）
#    → A1 6 组、A2 落盘 12 次、B1/C1 20 次：消息条数由 group_by 决定
# 2) 适配器预算压到 1200
python3 scripts/verify-alert-storm.py --fwd-args "--max-chars 1200"
#    → D3 红：30 条只展开 5 条（丢 83%）
```

D3 的判据不是"必须全部展开"（默认预算就是装不下），而是：丢的部分必须写明
`本页共 N 条`、且丢失比例 ≤ 50%。


## 监控自己瞎了，群里一个字都没有

129 数"一次故障响几条"，这一条问反面：Prometheus 停掉的两分钟，群里收到什么。
`scripts/verify-alert-blind.py`（7 项，约 4 分钟，会 `docker pause` user-service 与 Prometheus）：

| 项 | 实测 |
| --- | --- |
| A1 真规则 firing | for 60 + 评估 15，约 90 秒 |
| B1 停 Prometheus 110s 后 | 仍是 active（不消失、不报恢复） |
| B2 这段时间接收端 | 1 条（还是那条下线通知） |
| C1 同一时刻服务 | 仍暂停 |
| D1 Prometheus `/-/ready` | 超时（真瞎了） |
| D2 Prometheus 回来后 | 同一条，新增 0 条消息 |
| E1 全程消息序列 | firing（恢复零条、重报零条） |

### 反证

```bash
python3 scripts/verify-alert-blind.py --yes --flip
# 监控瞎着的时候把服务修好，再等 45 秒：
#   F1 通过（服务已恢复，AM 里仍 active、群里仍 1 条）
#   D2/E1 红（Prometheus 回来才发 resolved，全程 2 条：firing → resolved）
```

两个坑写进脚本注释了：接收端冷启动会重放历史通知（要先等 15 秒、清空落盘再记基线）；
`endsAt` 不能当判据（AM 对 active 的告警会把 endsAt 一直推在未来）。

## 监控自己瞎了，谁来喊

130 证明 Prometheus 停掉时群里静默。这一节验"那谁负责发现"，两个候选方案都被实测打回：
`scripts/verify-alert-watchdog.py`（11 项，约 6 分钟，会 `docker pause` Prometheus）。

### 方案一：让 Prometheus 抓自己（假解）

`prometheus.yml` 加 `job_name: prometheus` → `localhost:9090`，规则
`up{job="prometheus"} == 0`（`for: 2m`）。配置生效、运行态 `up` 等于 1，看着闭环了。

但规则是 Prometheus 自己评估的。暂停 105 秒后：Prometheus API 超时不可达，
AM 里 `YichenPrometheusSelfDown` **0 条**（D3 断言）。自抓自评是循环依赖。

### 方案二：发心跳（会骗人，得加东西）

`YichenWatchdog`（永远 firing）单独路由到宿主机 :9101、`repeat_interval: 1m`，
外部"超过 N 分钟没心跳"就算链路断了。问题：AM 会拿缓存重推。

| 项 | 实测 |
| --- | --- |
| A1 自抓的 job | `prometheus → localhost:9090` |
| A2 两条规则 | 心跳 `timestamp(vector(1))`、注解带 `$value` |
| B1 自抓通了 | `up{job="prometheus"} = 1` |
| B2 AM 里有心跳 | 1 条 `active` |
| C1 心跳到达 | 2 条，间隔 70.0 秒（repeat 60s + group_interval 10s） |
| C2 心跳新鲜 | 落后 7.7 ~ 17.7 秒（上限 90） |
| C3 群里不刷屏 | 本地接收端 0 条（catch-all 已用 `alertname!="YichenWatchdog"` 排除） |
| D1 暂停期间心跳照来 | 105 秒内又 2 条——不存在断流 |
| D2 只有时刻能揭穿 | 三条心跳的注解时刻全停在同一点，落后 133.9 秒 |
| D3 自抓自评救不了自己 | API 超时、AM 里 0 条 |
| E1 恢复后时刻重新走 | 100 秒内新鲜心跳，落后 7.7 秒 |

关键：webhook 载荷里没有 `value` 字段，只有注解能带出评估时刻——所以规则写成
`timestamp(vector(1))`，注解里 `{{ $value }}`。

### 反证

```bash
# 只改一处：expr 退回 vector(1)，注解去掉 {{ $value }}
cp deploy/prometheus/rules.yml /tmp/rules-before-flip.yml
# …改完 kill -HUP…
python3 scripts/verify-alert-watchdog.py --yes
#   7 / 11：A2 / C2 / D2 / E1 红
#   B1/B2/C1/C3/D1/D3 全绿——心跳照来、自抓照通、群里照静，假解"工作得很好，只是分不出生死"
cp /tmp/rules-before-flip.yml deploy/prometheus/rules.yml && \
  docker exec yichen-cloud-prometheus-1 kill -HUP 1
```

两个坑：新鲜度阈值不能按评估周期（15 秒）定——AM 重推的是上一次 flush 的内容，
正常状态实测落后 52.7 秒，改 90 秒；`YichenWatchdog` 永远 firing，promtool 写不出
"不触发"用例，`verify-alert-rule-test-coverage.py` 加了 `ALWAYS_FIRING` 白名单（只它一个）。

## 心跳断了，谁去喊人

131 把心跳发到 :9101，但那一头是 `alert-sink.py`——哑的落盘器，链路断了只会安静地少写几行。
这一节验 `scripts/watchdog-guard.py`：一个坐在 :9101 上、真会喊人的外人
（`scripts/verify-alert-deadman.py`，9 项，约 4 分钟，会 `docker pause` Prometheus **190 秒**）。
CI 上这一步实测 **126 秒**（run `51474422741`）；耗时涨回 200 秒以上，说明又有人在某个等待上白等。

它读心跳里的**评估时刻**（不是收到时间），超过 `--max-gap`（默认 120 秒）不往前走，
就绕过 Alertmanager 直接把 `YichenAlertPipelineDead` 推给群适配器（:9100）。
启动后 `--grace`（默认 240 秒）内收不到任何心跳时状态是 `starting`，不是 `ok`。

| 项 | 实测 |
| --- | --- |
| A1 守护进程起来了 | 判据=评估时刻，上限 120 秒、宽限 240 秒、绑 `0.0.0.0`，状态 `starting` |
| A0 容器方向进得来 | 从 `192.168.0.104:9101` 灌「5 秒前」，收下、判 ok |
| A2 容器里够得着 | `alertmanager` 容器内 `wget host.docker.internal:9101/status` 200 |
| A3 AM 真的推来了 | 60 秒内 beats `2 → 3`，评估时刻 `1798072263.336`，gap 37.8 秒 |
| B1 暂停后翻 alarm | 230 秒内，落后 121.9 秒（刚过上限） |
| B2 推到群适配器 | guard 日志「已推群 firing」+ 适配器收到文案 |
| B3 没走 AM | AM 里 `YichenAlertPipelineDead` 0 条 |
| C1 恢复后翻回 ok | 12.0 秒（unpause 后 AM 自己推回来），补一条 resolved |
| D1 两种判据的分水岭 | 同一份心跳：默认判 301.5 秒、`--naive` 判 1.4 秒 |

### 内建反证

D1 就是反证：同一份"陈旧心跳"（到达=现在、评估时刻=300 秒前）同时 POST 给
:9101（默认）和 :9102（`--naive`）：

```bash
python3 scripts/verify-alert-deadman.py --yes
#   默认：gap 301.5 → alarm → 推群
#   --naive：gap 1.4 → ok → 什么都不做（这就是 130/131 那个坑搬进新组件）
```

两个实例吃同一份载荷，唯一的变量是判据。两个坑：naive 实例收不到真心跳（AM 只往 :9101 推），
D1 得自己喂一份；适配器 `--dry-run` 不真发，B2 只能靠日志断言——这条链路的产物本来就是一段话。

### 判据得站在对方会来的那一侧

守护进程收的是 **Alertmanager 从容器里**推来的心跳，compose 给 AM 配的是
`host.docker.internal:host-gateway`。同一行配置两个平台两个意思：

| 绑定 | Mac（Docker Desktop 转发到 loopback） | Linux runner（host-gateway = docker0 网关） |
| --- | --- | --- |
| `127.0.0.1` | 通 | **直接被拒** |
| `0.0.0.0` | 通 | 通 |

132 头三次推 CI 全红就红在这：`watchdog-guard.py` 绑了 `127.0.0.1`，本地 9/9、
流水线里 9101 / 9102 都是 **0 条心跳**。同类的 `alert-sink.py` / `alert-forward.py`
一直绑 `0.0.0.0`，所以 131 在 CI 里是绿的。本地反向证明：

```bash
LAN=$(ipconfig getifaddr en0)
python3 scripts/watchdog-guard.py --port 9101 --bind 127.0.0.1 &
curl -s -o /dev/null -w '%{http_code}\n' "http://$LAN:9101/status"   # 000（连不上）
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9101/status # 200
```

所以 A0 从**非 loopback 地址**灌心跳、A2 从**真的 AM 容器里**探一次：
只从 `127.0.0.1` 测的判据，测的是"我能不能连上自己"，不是"对方能不能连上我"。

### 阈值怎么定的：先量噪声，再定线

第一版阈值 90 秒、心跳 `repeat_interval: 1m`，CI 上红了（run `51311281005` 第 45 步）。
本地复现才看清：AM 重推的是上一次 flush 的内容，**正常状态心跳内容就落后 47~81 秒**，
90 的线贴着噪声，A3 判"新鲜"随时会红。

修法是把噪声压小，不是把线抬高：

- `deploy/alertmanager/alertmanager.yml` 心跳路由 `repeat_interval: 1m → 15s`
  （`group_interval: 10s → 5s`）→ 实测推送间隔约 20 秒（AM 内部 tick 10 秒粒度）。
- 阈值 90 → 120 秒（最坏滞后 81 之上留 39 秒）。
- 暂停 100 → 190 秒（阈值 120 + 最坏滞后 72，断这么久必然越线）。

复跑要 9100/9101/9102 空闲（脚本自己 `free_port`）、`--yes` 必带，
跑完核对 `docker inspect -f '{{.State.Paused}}' yichen-cloud-prometheus-1` 应为 `false`。

### 手造心跳的时刻要写全

`"{:e}".format(stamp)` 只有 6 位小数位：`1798072228` 会变成 `1.798072e+09`，
解析回来差 228 秒——刚灌进去的"5 秒前"被判成落后 244.7 秒。用 `{:.12e}`。
这个精度坑原本藏在 D1 里没暴露（D1 只要求"落后 > 120 秒"，丢 200 秒也照样过），
是 A0 要求"刚灌的得判 ok"才把它逼出来的。

## guard 自己挂了，谁去喊人

132 让 guard 绕过 AM 喊人，可它自己一死，链条 `Prometheus → AM → guard → 群` 就断在
最后一跳——群里一片安静，和 130 一模一样。这一节验
`scripts/verify-alert-guard-liveness.py`（9 项，约 5 分钟，会真 kill 一次自己起的 guard）：

guard 暴露 `/metrics`，`prometheus.yml` 里 `job_name: watchdog-guard` 抓它
（`host.docker.internal:9101`），规则 `up{job="watchdog-guard"} == 0` 报
`YichenWatchdogGuardDown`（`bot="true"`，走正常告警通道进群）。两条路刻意不重叠：
guard 那条绕开 AM，Prometheus 这条走 AM。

| 项 | 实测 |
| --- | --- |
| A0 `/metrics` 读得出来 | 四项指标都在（state / beats_total / gap_seconds / sent_total） |
| A1 Prometheus 抓到了它 | `up{job="watchdog-guard"} == 1` |
| A2 指标是活的 | 灌一条 5 秒前的心跳后 `beats_total=1`、`state{state="ok"}=1` |
| B1 杀掉它 `up` 变 0 | 90 秒内 `up=0`（scrape 抓到连接被拒） |
| B2 规则响起来 | 200 秒内 `YichenWatchdogGuardDown` 进 firing（满 `for: 1m`） |
| B3 AM 里查得到 | AM 里 1 条——正常通道，和 132 的 B3 正好相反 |
| B4 群里真收到 | 适配器日志有「死信守护进程没了」 |
| C1 拉回来就恢复 | 150 秒内 `up` 回 1、告警消失、适配器收到恢复 |
| D1 内建反证 | guard 正判 alarm 时 `up` 仍是 1、这条规则不响 |

### 内建反证：拿错指标就会双喊

灌一条评估时刻是 300 秒前的心跳，guard 的 `state{alarm}` 变 1、`up` 仍是 1：

```bash
# 这一轮用的判据
up{job="watchdog-guard"} == 0              # 不响（人还在）
# 看起来更"语义化"但会误报的判据
yichen_watchdog_state{state="alarm"} == 1  # 响（而它正在替你喊）
```

`state` 回答"它怎么想"，`up` 回答"它在不在"。报警要的是后者。

### 三个坑

- **PromQL 的 `== 0` 在 Python 是假值**：`wait_for(lambda: prom_one('up{job="x"} == 0'))`
  会一路等到超时（序列值是 `0.0`，判假），而别的项却响了。查询写 `up{job="x"}`，
  在 Python 侧比 `== 0`。
- **scrape 间隔 15 秒，指标不是实时的**：灌完心跳 `sleep(4)` 断言读到的是旧值，
  要等一轮抓取（最多 60 秒）。
- **瞬态指标要直连读**：A2/D1 原来经 Prometheus 读 `yichen_watchdog_state`，scrape 15 秒
  一轮，而 AM 的下一拍真心跳会把 `alarm` 立刻翻回 `ok`——133 的 CI 就红在这一层读法上
  （`state{ok}=0`、`state{alarm}=0`）。改成直连 `GET :9101/metrics` 解析。
- **Mac 上无法反向验证 loopback**：绑 `127.0.0.1` 时 `curl 127.0.0.1:9101/metrics` 是 200、
  Prometheus 的 `up` 也还是 1（Docker Desktop 把 `host.docker.internal` 转发到 loopback）。
  本地能证明的是 `curl http://<lan-ip>:9101/metrics` 的 000；"绑错就抓不到"只在
  Linux runner 上真的暴露——132 的四次红就是它。

复跑：需要 Prometheus 已加载 `job_name: watchdog-guard`（改过 `prometheus.yml` 要重启
容器，本机没开 `--web.enable-lifecycle`，`POST /-/reload` 返回 403）、
9100/9101 空闲、`--yes` 必带。跑完 `up{job="watchdog-guard"}` 应为 0（脚本会 kill 掉
自己起的 guard），下次起 guard 才回 1。

## 投递成功 ≠ 被看见

133 之后链条是 `Prometheus → AM → 适配器 → 群`，可适配器拿到 200 只说明
**webhook 收下了**：机器人被踢出群、token 过期、群解散时，群里一条都没有，链路全绿。

这一节验 `scripts/verify-alert-channel-dead.py`（10 项，约 90 秒，自起假机器人与适配器）。
它不问"投递成不成功"，问的是**这个渠道多久没成功过**：

```
yichen_alert_forward_last_success_seconds{channel}   这个数字不走了 = 这个渠道死了
yichen_alert_forward_now_seconds{channel}            适配器自己的时钟
```

`now - last_success > 900` 就是 `YichenAlertChannelDead`（`bot="cross"`），AM 把它
路由到 `group-bot-secondary` → `:9100/alert?channel=dingtalk`，绕开死掉的那个渠道。

| 项 | 实测 |
| --- | --- |
| A1 四组指标在、数值自洽 | 起始 `last_success` feishu=0 dingtalk=0（0 = 从未成功过） |
| A2 Prometheus 抓到了适配器 | `up{job="alert-forward"} == 1` |
| B1 一页两渠道各 +1 | `ok{feishu}` 0→1、`ok{dingtalk}` 1→2 |
| B1b `last_success` 记上时刻 | `1798088198.637` |
| B2 飞书切坏只让飞书记账 | 回 19021 后 `fail{feishu}` +1，`ok{dingtalk}` 仍 +1 |
| B3 冻住的时刻 | 还是 `1798088198.637`，同时 dingtalk 还在往前走 |
| B4 规则在且 `bot="cross"` | 23 条规则里找到 `YichenAlertChannelDead` |
| C1 恢复后归零 | `consecutive_failures{feishu}=0`、`last_success` 重新前进 |
| B5 跨通道兜底只走钉钉 | AM 200；钉钉 +1、飞书 +0（假机器人侧同样） |
| D1 反证：不写 `?channel=` | feishu +1、dingtalk +1 |

### 反向证明：把 `?channel=` 去掉，B5 必须红

```bash
# alertmanager.yml 里 group-bot-secondary 的 url 去掉 ?channel=dingtalk 后 reload
[FAIL] B5 跨通道兜底只走钉钉 — AM=200，钉钉 +1、飞书 +1，假机器人侧 钉钉+1 飞书+1
9 / 10 通过
```

改回来再跑回到 10/10。这一步证明 B5 测的是"隔壁渠道被挡住"，不是"飞书碰巧坏了"。

### 15 分钟那个窗不在这里等

时间窗由 `deploy/prometheus/rules_test.yml` 第 31 组钉住：喂
`now=1000, last=99` → 901 响、`last=101` → 899 不响、`last=0` → 被 `> 0` 挡住。
运行时验的是数据面（数字会不会冻）和路由面（`?channel=` 挡不挡得住）。

### 四个坑

- **AM 的 webhook URL 读不出来**：`/api/v2/status` 里是 `url: <secret>`，
  `?channel=dingtalk` 静态验不了，只能行为验。静态那半只验 route 与 matcher。
- **`generatorURL` 必须是合法 URI**：写 `verify-alert-channel-dead` 被
  `422 0.generatorURL in body must be of type uri` 拒掉，要写完整 `http://…`。
- **秒级 `startsAt` 会撞页**：页指纹是 `status + (alertname, startsAt)`，不看
  annotations；同一秒发的两页被当同一页跳过，而**去重跳过不记账**——表现是失败计数
  一动不动。用例的 `startsAt` 要带微秒。
- **PromQL 的 `and` 返回左边样本**：`$value` 是左边的值。差值写左边才是"落后多少秒"；
  同一个 `-` 还要求两侧标签集一致，`now_seconds` 不带 `channel` 就只能 `ignoring()`，
  结果里也就没有渠道名了。

复跑：需要 Prometheus 已加载 `job_name: alert-forward`（本机没开
`--web.enable-lifecycle`，改 scrape 配置要 `docker compose up -d --force-recreate
prometheus`，`POST /-/reload` 会 403）、AM 已 reload 后有 `bot="cross"` 路由
（reload 偶发第一次 500，重试一次）、9100 与 9112 空闲。跑完适配器会被脚本停掉。

## 消息到了群里，但没人管

`scripts/verify-alert-escalation.py`（9 项，本机实测 1 分 29 秒）。
它自起三样东西：假机器人 `:9113`（记下每条收到的整页文本）、适配器 `:9100`
（两个渠道都指向假机器人）、升级进程 `:9103`（`--after 600 --interval 5`，
升级发往 `?channel=dingtalk`）。Prometheus 与 AM 用现成的。

### 判据不是"发了没有"

| 项 | 断言 | 说明 |
| --- | --- | --- |
| A1 | `/metrics` 有 `tracked`/`sent_total`/`oldest_seconds` | 心跳与未来 `startsAt` 都不进跟踪 |
| A2 | `up{job="alert-escalate"} == 1` | 抓不到就 `return finish()`，后面的没有意义 |
| B1 | 11 分钟前（>600 秒）的告警被升级 | 文案带 `【升级】` 前缀 |
| B2 | 再等两轮仍然只有 1 条 | 反复升级等于把升级变成噪音 |
| C1 | `endsAt` 到点后连续 3 轮见不到就清账 | 用短 `endsAt` 造恢复，见下 |
| C2 | 同一台机器再响能再升级 | 清账不是为了少发，是为了下一次还能发 |
| D1 | **反证**：2 分钟前的（<600 秒）不升级 | `--after 60` 时这一项会红 |
| E1 | `YichenAlertEscalatorDown` 在且 `bot="true"` | 看门人自己也要被看 |
| F1 | **反证**：30 分钟前、`severity=critical` 的 `YichenWatchdog` 不升级 | 清空 `PROBE_ALERTS` 会红 |

F1 特意用 `severity=critical` 的心跳：这样唯一能挡住它的是"按名字排除探针"那条，
用 `severity=none` 会被严重度顺手挡住，反证等于没证。

### 反向证明

```bash
# 一：阈值压到 60 秒 → D1 红（8/9），其余八项仍绿
python3 scripts/verify-alert-escalation.py --after 60

# 二：去掉探针排除 → F1 红（8/9）
#   把 alert-escalate.py 的 PROBE_ALERTS = {"YichenWatchdog"} 临时改成 set()
python3 scripts/verify-alert-escalation.py
```

### 四个坑

- **AM 不会把 active 改回 resolved**：POST 过去的 `endsAt`，AM 返回 200，但条目
  仍是 `active`、`endsAt` 还是原来那个未来时刻。造恢复只能给短的 `endsAt` 等它到点。
- **resolved 之后还挂 1 分钟**（`resolve_timeout`）才从 `/api/v2/alerts` 消失，
  期间推同 fingerprint 的新告警进不来——"再响一次"必须先等它真消失。
- **同 fingerprint 重新推入保留旧 `startsAt`**，只更新 `endsAt`。用例的 instance 必须
  每轮唯一，否则第二遍被适配器按页去重跳过，C2 假红。
- **整页投递会把别的告警带过去**：用"假机器人收到含本实例的页数"当计数，会把别人的
  升级算到这条头上。计数只能看升级进程日志里按 instance 打的"已升级"行（B2 因此在
  日志里补了 instance）。

### 写测试时踩的两个"假绿"

- `inst()` 少写 `:9999`：日志里当子串够用，和 AM/跟踪表的完整名字精确比较永远不相等，
  "它已经不在跟踪表里了"读一次假绿一次。
- `/status` 读失败返回空集合：任何"它不在里面"的断言都会假绿。改成读不到返回 `None`，
  判据要求"读到了且不在里面"。

复跑：需要 Prometheus 已加载 `job_name: alert-escalate`（本机没开
`--web.enable-lifecycle`，改 scrape 配置要 `docker compose up -d --force-recreate
prometheus`）、9090/9093 可达、9100/9103/9113 空闲。跑完适配器与升级进程都会被脚本停掉。

## 账本自己哑了，谁去喊人

`alert-sink.py`（`:9099`）是 catch-all 路由的落点，群里消息会被刷掉、账本不会。
136 把它写在 `chain-coverage.yml` 的 `unscraped` 里，理由是"它死了还能靠群消息看见故障本身"。
150 推翻了这条理由：群里看得见的是故障，看不见的是账本死了——**恰恰因为它一死群里一切正常**。

| 项 | 做什么 | 判据 |
| --- | --- | --- |
| A0 | 起 sink，灌一条 POST | `records_total` 增量 ≥1、账本真有行 |
| A1 | Prometheus 抓到了 | `up{job="alert-sink"} == 1` |
| A1.5 | **先证明 Prometheus 自己写得进盘** | `/api/v1/rules` 所有 `lastError` 为空 |
| A2 | 旧账先消掉 | `YichenAlertSinkDown` 自己 resolved 且 AM 空 |
| B1 | 反证：活着、正常收发时不响 | 150 秒里三条规则都不响、群里 0 条 |
| B2 | 真停 sink | `up=0` → for 1m → `firing` → AM → 群里增量 |
| C1 | 起回来 | `up=1` 且 `firing` 消失 |
| D1 | **能收不能写** | 文件 400 + 目录 500 → 3 条全 500、Δrequests≥3 而 Δrecords=0、ΔwriteErrors≥3；权限还回去后又记账；`YichenAlertSinkWriteFailing` 进 firing、AM 1 条、群里有消息 |

`A1.5` 是本轮踩出来的：本机 Docker 虚拟盘写满时，Prometheus 所有规则都是
`health=err` / `write to WAL: no space left on device`。规则**照样 firing**，但 `ALERTS`
序列是空的——所有"等到 firing"的判据都会读成"没响"，而 `not firing(...)` 那种反向写法
**恒真**。没有这一项，脚本会用最大的绿字告诉你"一切正常"。

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-alert-sink-liveness.py` | **8/8**，D1 打"3 条全 500、Δrequests=3 而 Δrecords=0、ΔwriteErrors=3；…WriteFailing 进 firing、AM 1 条、群里 2 条" |
| 加 `--blind-write` | **7/8，只 D1 红**（3 条全 200、Δrecords=3、firing=False） |

D1 只端到端验 `YichenAlertSinkWriteFailing`（`increase[10m] > 0`、`for 1m`），不验 `Stale`：
后者判的是"10 分钟窗口内有请求、零记录"，前面 A0/B1 的成功记录还在窗口里（counter reset
会被 `increase` 并入），等它自然到期要 10 分钟。`Stale` 与两条规则的**恢复**都交 promtool：
第 35 组（请求涨/记录不动 → firing；静默期、正常期两个反例不响）、第 36 组（写失败 →
firing；恒 0 → 不响）、第 37 组（写坏过、之后不再涨 → 2 分钟时在响，15 分钟时窗口滚过不再响）。

这两条规则从 150 的 CI 首跑里长出来：结算审计脚本 `verify-metric-coverage.py` 第 25 步把
新指标判成"规则引用了不存在的指标名"——脚本自己现写的 `/metrics` 必须在
`deploy/prometheus/metric-coverage.yml` 的 `declared_extra` 里登记，否则静态扫描看不见它。
`write_errors` 顺手做成规则（不等 10 分钟窗口、写坏的第一分钟就响），`file_bytes` 进白名单
（没有可判的绝对阈值：空账本由 `Stale` 抓、写失败由 `WriteFailing` 抓）。

跑之前确认 Prometheus 的规则健康：`curl -s localhost:9090/api/v1/rules?type=alert` 里
任何 `lastError` 非空都先修环境（本机是 `docker builder prune -f` 腾地方再重启 Prometheus）。

### 适配器那一步的 A0：先清场，再看文案

`verify-alert-forward.py`（CI 第 29 步）在 150 的回写轮里 3 秒红了，而本地同一条命令 15/15 绿。
拿不到 CI 的 step 日志，所以不猜根因，只修"红了说不清为什么"这件事：

| 项 | 判据 |
| --- | --- |
| A0 | 7 个端口（9100~9104、9200、9202）都 bind 得上；被占就红并打出 `lsof`/`ss` 的 pid 与命令行 |
| A | 不只看进程活着，还要 `GET :9100/` 真答话；失败打退出码 + `/tmp/verify-forward-9100.log` 尾部 |
| H | 只认"dry-run 探针有没有被投出去"，不数"这一秒机器人一共多了几条"（在途投递会误伤） |

另外挂了 `atexit` 与 `SIGTERM`/`SIGINT` 兜底：CI 超时被就地打断时也要把自己起的适配器收干净，
否则 9100 上留一个孤儿，下一轮起不来报的却是"端口被占？"。

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-alert-forward.py` | **16/16**；首行 `[PASS] A0 端口预检 — … 都空闲` |
| 先 `python3 -m http.server 9100` 再跑 | **0/1**，A0 红并点名占用者 |
| 跑到一半 `kill -TERM` | `9100`/`9102` 都空，不留孤儿 |

## Alertmanager 自己哑了，谁去喊人

`chain-coverage.yml` 把 AM 写在 `unscraped`，理由是"由 132 的 guard 覆盖"。132 验的是
guard 自己被杀、以及 pause **Prometheus**（走"校准源过期"分支）；**pause AM 从没测过**
（走"心跳不来、gap 涨过 120"分支）。这一项把它变成门禁。

| 项 | 做什么 | 判据 |
| --- | --- | --- |
| A0 | 前置 | guard 已收到心跳：`state=ok`、`gap` 有值、`beats>=1` |
| A1 | 反证 | 不 pause，等 75 秒：群里 0 条「心跳断了」 |
| B1 | 真 pause | 150 秒内群里出现一声「告警链路心跳断了」，并报出盲窗秒数 |
| B2 | 不刷屏 | 再等 45 秒，这条文案不增 |
| C1 | unpause | AM 重新答话，群里出现「心跳恢复」 |
| D1 | 断链期间没丢 | 暂停期间 `prometheus_notifications_errors_total` 在涨，恢复后 `sent_total` 接着涨 |

### 盲窗是怎么算出来的（实测对表）

`--max-gap` 默认 120 秒。AM 一停下来，心跳不再进 guard，`gap` 就从**最后一次心跳内容
的评估时刻**开始涨——所以盲窗不是 120 秒，而是 `120 − 那一刻已有的滞后`：

| 场景 | pause 时 gap | 实测出声时刻 |
| --- | --- | --- |
| `/tmp/exp151.log` | 45.3 | **+80 秒** |
| 主路第 2 跑 | 64.1 | **+51 秒** |
| 主路第 3 跑 | 36.2 | **+84 秒** |

滞后本身随抓取节奏在 36~64 秒之间浮动（132 记过正常水位 47~72 秒），所以盲窗落在
**51~84 秒**。`--max-gap` 不能再调小：调到 60 会低于正常滞后，天天误报。

### D1 为什么不用"探针告警"

最初的写法是：pause 前灌一条 `bot="true"` 的探针进 AM，unpause 后看它是否又回群。
实跑连红两次，三个原因叠在一起——适配器 300 秒去重窗口、AM 的 `resolve_timeout: 1m`
（暂停超过 1 分钟，恢复时它已被判过期）、`group_interval` 的批次合并。红在哪个上都说不清。

换成 Prometheus 自己的两本账：**它在 AM 不答话时记失败并重试，恢复后成功计数继续涨**。
这两条曲线是"积压没丢"的机制证据，与去重、过期、合并无关。实测：暂停约 96 秒里
`errors` 涨 **15**，`unpause` 后 `sent` 从 3678 走到 3698。

### 反证

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-am-blind.py` | **6/6** |
| 加 `--blind-hold` | **2/6**：A0/A1 绿，B1/B2/C1/D1 四项红（不制造断链 → 什么都证明不了） |

反证也把流程走完（不提前 `return`）：项数恒为 6，少一项就等于让看的人以为那一项通过了。

### 豁免要有证据（`verify-chain-coverage.py` 的 B3）

`chain-coverage.yml` 的每个 `unscraped` 条目现在必须带：

```yaml
evidence: scripts/verify-am-blind.py#B1 pause 后 51~84 秒群里出现一声
```

B3 校验三件事：脚本文件在、脚本内容里真有 `#` 后那个项名、证据里带数字。
把这一行注释掉，B3 立刻红（5/6）——**豁免不是免检，是把检查挪到别处并留下凭据**。

### 流水线里跑它：9101 上的哨兵要先收掉

本地手跑 9101 是空的，流水线里不是。往前第七步「guard 自己挂了谁去喊人」跑完会**故意留守**
一个 guard 在 `:9101`（不让 `up{job="watchdog-guard"}` 变 0 多出一条假告警），pid 写在
`/tmp/yichen-guard-liveness.pid`。首跑 CI `52075261949` 就是开局红在
`[FAIL] Z 端口 9101 被占用`。

| 时机 | 动作 | 为什么 |
| --- | --- | --- |
| 起自己的 guard 前 | 有 pid 文件就 `kill -9 $(cat …)` 再 `rm -f` | 同一套约定：只认上一步写下的 pid，不 `pkill`、不按端口猜 |
| 自己跑完 | `nohup` 起一个新 guard、pid 写回同一个文件 | 不留守的话 `up=0`，1 分钟后 `YichenWatchdogGuardDown` 会响，后面每一步都在一条假告警上做基线 |

写法陷阱（踩过）：`cd repo && nohup … &` 里的 `$!` 是外层复合命令的子 shell，不是 python 的 pid；
按它写文件再 kill 只杀掉子 shell、端口照样占着。`nohup … &` 必须单独成行。
实测按正确写法：写下的 pid = 实际监听者，`kill -9` 后 `lsof -iTCP:9101` 为空，主路重跑仍 **6/6**。

### 加项数要连门禁一起改

151 把这一项的项数从 6 加到 7（多了 B3「豁免要有证据」），但流水线里的自证串没跟着改：
run `52084116098` 里脚本明明打出 `7 / 7 通过`、`CHECKS=7 PASS=7`，步骤却因为没匹配到
`CHECKS=6 PASS=6` 被判「脚本没跑完」而红。

| 层 | 判据 | 改项数时要一起改 |
| --- | --- | --- |
| 脚本 | 末行 `CHECKS=<n> PASS=<n>` | 自动，不用改 |
| 流水线 | `grep -qE "^CHECKS=<n> PASS=<n>$"` | **要改**，否则全绿也判红 |
| 151 那一步 | `grep -qE '^[0-9]+ / <n> 通过$'` | **要改** |

整个 workflow 里只有这两处硬编码项数，加项时扫这两行即可。


## 静默是人的豁免，也得有期限

151 把"配置里写的豁免"变成"要有实测证据"，静默是同一个东西的另一半：它不在文件里，
在 Alertmanager 的运行时状态里。一条 `matcher` 命中的 silence，会让告警照样 firing、
`/api/v2/alerts` 里照样查得到，只是不再往群里发——所以「AM 里查得到」这条判据在这一层
会读成"链路正常"，而那一页永远不会出现。

`scripts/verify-alert-silence.py`（8 项，约 3 分 20 秒，自己起 `alert-sink.py` :9099，
只读 AM 的 `/api/v2/*`）。

| 项 | 做什么 | 判据 |
| --- | --- | --- |
| Z | 端口预检 | 9099 空闲；被占就红并打出 pid（不替你杀进程） |
| A0 | 前置 | AM 就绪、sink 是我这个进程、注入前 0 条基线 |
| A1 | 建 75 秒静默后注入 | `state=suppressed` 且 `silencedBy` 含刚建的那条 id |
| A2 | 静默窗口 | 75 秒里该条落盘 **0** 次 |
| B1 | 到期 | 60 秒内补 1 次，`state` 回 `active`、`silencedBy` 清空 |
| B2 | 再等 30 秒 | 仍 1 次（到期是恢复投递，不是放开重发） |
| C1 | 反证：matcher 打错一个后缀 | 那条一直 `active`、静默期内就落盘了——台账上的静默没罩住它 |
| D1 | 期限审计 | 真实台账无超限；造一条超限的能点名；到期 AM 自己标 `expired`、审计自动干净 |

### 实测对表（`/tmp/exp152.log`）

注入两条同构探针（同 alertname、同 application、不同 instance），A 建 90 秒静默，
B 的 matcher 多打一个后缀。

| t+ | A（被静默） | B（matcher 打错） |
| --- | --- | --- |
| 0s | `suppressed`、`silencedBy=[f5347e09…]`、落盘 0 | `active`、落盘 0 |
| 10s | 同上，仍 0 | `active`、**落盘 1**（已经进群） |
| 90s | 到期 → `active`、`silencedBy=[]`、仍 0 | 1 |
| 100s | `active`、**落盘 1**（补发） | 1 |
| 210s | 1（没有狂补） | 1 |

三件事：静默期间真不出声；到期补发一次——**静默不是 resolve**；matcher 打错就完全没生效。

### 三个坑

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 假反证 | `--blind-hold` 第一版"静默照建、把 `sid` 置 None"。4/8 看着对，但红的是 `sid is None` 这个记账分支；旁路观测显示反证里 A 条一直是 `suppressed` | 反证**根本不调** `silence()`，失败理由改印真实观测（`state=active`、落盘 1 条） |
| instance 复用撞组 | 写死 `silence-a:8200`，上一轮探针 `endsAt` 还在 15 分钟内 → 落进同一组，首推要等 `group_interval` 30 秒 | instance 编本轮记号（`<tag>-a:8200`），永远是全新组。129 的 storm 记过同一个坑 |
| 端口通不等于我的进程 | 只探 9099 通不通；上一轮 sink 还坐着时本次进程秒退，探测却成功 → 写盘写到别人文件，"收到几条"全读成 0 | 探测后再确认 `proc.poll() is None`（140：先问这是谁的） |

### 反证

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-alert-silence.py` | **8/8** |
| `python3 scripts/verify-alert-silence.py --blind-hold` | **4/8**：A1/A2/B1/B2 红，且红在真观测；A0/C1/D1 绿，项数恒为 8 |
| `python3 scripts/verify-alert-silence.py --audit-only` | 只跑 D1（秒级）；台账里没有超限静默时绿 |

收尾会把注入的探针标成已结束（`endsAt` 改成现在）；不收的话它们会陪着后面每一步的接收端。

## 静默会吞掉恢复，过期补发只补「还在 firing 的」

152 量清了"静默期不出声、到期补 1 条 firing"——补发成立是因为故障还在。这一轮问另一面：
故障在静默期内自己好了，群里会收到什么？实测**什么都收不到**，而且不是"慢半拍"。

`scripts/verify-silence-swallows-recovery.py`（8 项，本机约 3 分钟，自起 `alert-sink.py`
:9099，只读 AM 的 `/api/v2/*`，建一条 60 秒静默，自己会过期）。

| 项 | 做什么 | 判据 |
| --- | --- | --- |
| Z | 端口预检 | 9099 空闲；被占就红并点出占用（不替你杀进程） |
| A0 | 前置 | AM 就绪、sink 是我这个进程、注入前 0 条基线 |
| A1 | 静默生效 | `state=suppressed` 且 `silencedBy` 指认得 |
| A2 | 静默期自愈 | 标记已结束后，剩余窗口里 firing 0 条、resolved 0 条 |
| A3 | AM 里已消失 | `absent`——补发没有对象，这就是"到期补不回来"的原因 |
| B1 | 到期也不补 | 到期后 45 秒仍 0/0 |
| B2 | 不延迟补 | 再等 30 秒还是 0/0 |
| C1 | 对照组 | 同样的注入与自愈、不建静默 → firing 1 条 + resolved 1 条 |
| D1 | 台账整洁 | AM 把那条静默标成 `expired`，本轮无 `active` 残留 |

### 实测对表

静默组（`/tmp/exp153.log`，75 秒静默，30 秒时自愈）与对照组（`/tmp/exp153b.log`，同样注入
与自愈、不建静默）：

| t+ | 静默组 sink | 对照组 sink |
| --- | --- | --- |
| 注入后 12 秒 | 0 | firing 1 |
| 自愈后 10 秒 | 0（AM 里已 `absent`） | firing 1 + resolved 1 |
| 静默到期后 45 秒 | 0 | 1 + 1 |
| 再等 30 秒 | 0 | 1 + 1 |

对照组是整套"0 条"的尺子：没有它，静默组那几行 0 分不清是静默生效，还是这种注入方式
本来就不产生通知。151 与 152 各栽过一次同类跟头（反证只改记账、不真造条件）。

### 反证

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-silence-swallows-recovery.py` | **8/8** |
| `python3 scripts/verify-silence-swallows-recovery.py --blind-hold` | **3/8**：A0/C1/D1 绿；A1/A2/A3/B1/B2 红，红在真观测（A 条 `active`、窗口内先收到 firing） |
| `python3 scripts/verify-silence-swallows-recovery.py --audit-only` | 只读台账看有没有活着的静默（秒级） |

收尾会把自己注入的探针标成已结束；静默是 60 秒的，自己过期，不需要也不存在"删除"。

## 静默的作用域是标签，不是告警身份

152 量时间维度、153 量边界，这一轮量作用域：一条静默到底盖住多少东西？答案在 `matchers` 里
——只写 `application` 的静默会把该服务下所有 alertname 一起罩住，而台账上只看得到
"一条静默、一个 matcher"。

`scripts/verify-silence-scope.py`（8 项，约 3 分钟，自起 `alert-sink.py` :9099，只读 AM 的
`/api/v2/*`，建三条短命静默：宽 60 秒 / 窄 20 秒 / 打错值 100 秒，全部自然过期）。

| 项 | 做什么 | 判据 |
| --- | --- | --- |
| Z | 端口预检 | 9099 空闲；被占就红并点出占用（不替你杀进程） |
| A0 | 前置 | AM 就绪、sink 是我这个进程、注入前 0 条基线 |
| A1 | 宽度 | 同 application 下三个不同 alertname 全 `suppressed`，`silencedBy` 都指认同一条宽静默 |
| A2 | 期内不出声 | 三条在窗口里 sink 0 条，而同一次注入的域外那条已进 1 条 |
| B1 | 域外不受影响 | 另一个 application 的同名告警 `active`、sink ≥1 |
| B2 | 到期各补一次 | 到期后三条各 1 条 |
| B3 | 不重发 | 再等 30 秒仍是各 1 条 |
| C1 | 反证 | 台账上还活着一条 `application` 打错后缀的静默，三条却全回 `active` |
| D1 | 审计认宽度 | `--audit-only` 点名「不含 alertname 的宽静默」，含 alertname 的窄静默不点 |

### 实测对表

`/tmp/exp154.log`（一条只按 `application=yichen-gateway` 的 45 秒静默，注入 4 条探针）：

| t+ | gateway 下三条 | payment 一条（对照） |
| --- | --- | --- |
| 15s | 全 `suppressed`，sink 0 | `active`，sink 1 |
| 30s | 同上 | 同上 |
| 48s（到期） | 全回 `active` | 仍 1 |
| 78s | 到期后各补 1 | 仍 1 |

### 三个坑

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 反证不能与宽静默同时做 | 宽静默把"准备用来证明打错值没罩住"的告警也按住了，C1 等不到 `active` | 打错值那条晚 40 秒到期，C1 移到宽静默过期后判 |
| 审计与观察抢窗口 | 睡满 `silence-wait` 再审计，静默刚好过期，点名落空 | `--quiet-window` 默认 `silence-wait - 15`：观察 45 秒、审计留 15 秒 |
| 自造窄静默压到后面的项 | D1 的窄静默盖住 a 且寿命太长，C1 判"三条全 active"时 a 仍 `suppressed` | 窄静默改 20 秒；C1 只看 b/c，a 交给 B2 |

### 反证

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-silence-scope.py` | **8/8** |
| `python3 scripts/verify-silence-scope.py --blind-hold` | **2/8**：A0、B1 绿；A1/A2/D1/C1/B2/B3 红，红在真观测 |
| `python3 scripts/verify-silence-scope.py --audit-only` | 只审宽静默（秒级）；台账上 0 条宽静默时绿 |

收尾会把自己注入的探针标成已结束；三条静默都短命，自己过期，不留脏状态。

## 静默只是把债攒着，到期那一刻一次喊出来

152–154 量的都是 AM 自己怎么算静默。这一轮量下游：静默对升级引擎意味着什么。
`alert-escalate.py` 的 `fetch_firing()` 只认 `state == "active"`，`suppressed` 既不进跟踪表
也不升级——看似"静默把升级一起按住了"，其实只是延后：`age` 从 `startsAt` 算，静默一到期
第一轮轮询就够 `--after`，立刻喊一次「已经 N 分钟没人管」，而那 N 分钟里群里一声没有。

`scripts/verify-silence-defers-escalation.py`（8 项，约 100 秒，自起 `alert-escalate.py`
:9103（`--after 25 --interval 3`）与假群接收器 :9115，只读 AM 的 `/api/v2/*`）。

| 项 | 做什么 | 判据 |
| --- | --- | --- |
| Z | 端口预检 | 9103 与 9115 都空闲；被占就红并点出占用（不替你杀进程） |
| A0 | 前置 | AM 就绪、引擎 `/health` 200、本次两条探针都还没进跟踪表 |
| A1 | 静默期内不跟踪 | 那条 `state=suppressed`、`silencedBy` 指认静默，`/status` 的 items 里没有它 |
| A2 | 静默期内不升级 | 窗口里属于它的消息 0 条，而同一次注入的域外那条已到 |
| B1 | 到期立刻补喊一次 | 静默过期后 15 秒内收到 1 条【升级】 |
| B2 | 只喊一次 | 再等 20 秒仍是 1 条 |
| C1 | 对照（尺子） | 域外那条 `--after` 一到就升级，证明门槛本身是通的 |
| D1 | 这段账是攒着的 | 文案「已经持续 N 分钟」≥ `startsAt` 之前的时长，不是从"开始跟踪"重新计时 |

C1 排在 A1/A2 之前是刻意的：先证明门槛通，否则 A2/B1 的 0 条分不清是静默生效还是引擎没工作。

### 实测对表

`/tmp/sc155b.log`（静默 `application=yichen-gateway` 40 秒，两条探针 `startsAt` 都在 600 秒前）：

| t+ | 域外那条（尺子） | 静默里那条 |
| --- | --- | --- |
| 4s | 进跟踪表、立刻升级 1 条 | `suppressed`，items 里没有它 |
| 20s | 1 条 | 0 条 |
| 40s | 1 条 | 静默到期，AM 标 `expired` |
| 46s | 1 条 | 回 `active`，第一轮轮询就升级「已经 11 分钟没人管」 |
| 66s | 1 条 | 仍 1 条 |

### 三个坑

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| "跟踪表为空"不是前置条件 | 首跑 A0 红：`tracked=11`，items 里是现场真实的 active 告警（服务容器停着） | 判「本次 tag 的探针还不在跟踪表里」；无关消息按 `run` 标签过滤 |
| 真实告警被静默连带按住 | `application=yichen-gateway` 也罩住现场那条真实 gateway down，到期同样补喊 | 实验副作用，不计入判定；静默尽量窄、跑完自然过期 |
| D1 要留 `for` 的余量 | 实测 11 分钟而门槛 10：多出的 1 分钟是规则 `for` 加静默期本身 | 判据取下界「≥ startsAt 之前」，写 `== 10` 会因 `for` 误红 |

### 反证

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-silence-defers-escalation.py` | **8/8** |
| `python3 scripts/verify-silence-defers-escalation.py --blind-hold` | **3/8**：Z、A0、C1 绿；A1/A2/B1/D1/B2 红，红在真观测 |

收尾会杀掉自己起的两个进程、把注入的探针标成已结束、删掉状态文件。

## 升级不能假装那段时间有人在看

155 证明静默到期会立刻补喊一次「已经 N 分钟没人管」，但那 N 分钟里有一段群里一条消息都没有
——「没人管」和「没人被告知」是两件事、两个责任人，文案混成一句等于把静默从记录里抹掉。

这一轮给 `alert-escalate.py` 加静默账（`SILENCED[fp]`：first / seconds / silenceIds，不落盘），
升级时若 ≥30 秒就在 `description` 里点一句「其中约 X 它在静默里（静默 <id>）：那段时间群里
没有消息，不是没人管，是没人被告知」。`--blind-silence` 是不记这笔账的反证开关。

`scripts/verify-escalation-tells-silence.py`（9 项，约 3 分钟，自起引擎 :9103
（`--after 20 --interval 3`）与假群接收器 :9116；先跑主路，再重启一个 `--blind-silence`
的引擎做 D1）。

| 项 | 做什么 | 判据 |
| --- | --- | --- |
| Z | 端口预检 | 9103 与 9116 空闲 |
| A0 | 前置 | AM 就绪、引擎 `/health` 200、本次探针不在跟踪表、静默账为空 |
| C1 | 对照（尺子） | 域外那条 `--after` 一到就升级 |
| A1 | 静默期内记上了 | `silencedItems` 有这条、`silencedBy` 指认静默、`seconds` 在涨 |
| A2 | 静默期内仍不升级 | 窗口里属于它的消息 0 条 |
| B1 | 到期升级 1 条 | 静默过期后 15 秒内 1 条 |
| B2 | 文案点名静默 | 含「在静默里」，抠出的秒数与静默账吻合（±20 秒） |
| C2 | 不误伤 | 域外那条文案里没有这句话 |
| D1 | 反证 | `--blind-silence` 下升级照发、文案不说话 |

### 实测对表

`/tmp/sc156b.log`（静默 `application=yichen-gateway` 45 秒，探针 `startsAt` 在 600 秒前）：

| 时点 | 观测 |
| --- | --- |
| 静默期内 | `/status.silencedItems` 有 `ts-b-held:8088`，`seconds=9.0` 一路在涨；收集器 0 条 |
| 到期后 | 升级 1 条，description 末尾「其中约 39 秒它在静默里（静默 93fdad10）…」 |
| 对照那条 | 升级 1 条，description 长度 68，没有静默那句 |

### 三个坑

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 文案粒度 | 静默 45 秒若按分钟写就是「约 0 分钟」 | ≥60 秒按分钟、30~59 秒按秒；B2 按秒抠、容差 ±20 秒 |
| 反证的 `sid` 是 None | `--blind-hold` 下日志 `sid[:8]` 当场 TypeError | 所有涉及 `sid` 的语句加 `if sid` |
| 秒数是观察值 | `--interval 3` 下最后值 42/39 秒而非 45 | 判据容差 ±20 秒，文档注明"观察值不是权威时长" |

### 反证

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-escalation-tells-silence.py` | **9/9** |
| `python3 scripts/verify-escalation-tells-silence.py --blind-hold` | **5/9**：Z、A0、C1、C2、D1 绿；A1/A2/B1/B2 红，红在真观测 |

收尾会杀掉自己起的引擎、把注入的探针标成已结束、删状态文件；两条静默都短命，自然过期。

## 静默账要跨得过重启

156 的静默账只在内存里。引擎重启是常态，静默动辄几小时；最坏的窗口是「引擎在静默期内被停掉、
静默期满后才起来」——新进程一次都没见过 `suppressed`，那句「已经 N 分钟没人管」就不提静默。

这一轮把静默账写进 `--state-file`（`silenced` 段，version 2），`seconds` 用 `now - first` 兜底；
`/status` 加 `silencedRestored`。`--blind-state` / `--blind-silence` 任一在场就不写不读。

`scripts/verify-silence-account-survives-restart.py`（9 项，约 3.5 分钟，自起引擎 :9103
（`--after 20 --interval 3`）与假群接收器 :9117；静默 45 秒，引擎在期中被停掉、到期后才起来）。

| 项 | 做什么 | 判据 |
| --- | --- | --- |
| Z | 端口预检 | 9103 与 9117 空闲 |
| A0 | 前置 | AM 就绪、引擎在位、本次探针不在跟踪表、静默账为空 |
| C1 | 对照（尺子） | 域外那条 `--after` 一到就升级 |
| A1 | 重启前记上了 | `silencedItems` 有这条、`seconds` 在涨 |
| A2 | 重启后账还在 | 新进程没看见过 `suppressed`，`silencedItems` 仍有它、`seconds > 0` |
| A3 | 进程自己说读了账 | `silencedRestored ≥ 1` |
| B1 | 到期升级 1 条 | 重启后 20 秒内 1 条 |
| B2 | 文案仍点名静默 | 含「在静默里」且秒数抠得出来（±20 秒） |
| D1 | 反证 | `--blind-state` 同一流程，重启后账为空、文案没有这句话 |

### 实测对表

`/tmp/sc157b.log`（静默 `application=yichen-gateway` 45 秒）：

| 时点 | 观测 |
| --- | --- |
| 重启前 | `silencedItems` 有 `rs-b-held:8088`、`seconds=9.0` |
| 引擎停掉 → 静默到期 | AM 标 `expired`；状态文件 4105 字节 |
| 重启后 | 那条已 `active`，但 `silencedItems` 仍有它、`seconds=45.7`（只能来自文件）；`silencedRestored=2` |
| 升级 | 文案「其中约 46 秒它在静默里（静默 ca7d49d2）…」 |

### 三个坑

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 重启时机 | 期中重启时静默未到期，新进程又看见 `suppressed` 自己记账（首跑 D1 红：`seconds=6.0`） | 引擎必须在静默期内死掉、到期后才起来；`seconds` 9→45.7 才说明来自文件 |
| `--blind-state` 仍实时观察 | 反证里 `silencedItems` 也可能有值 | D1 判「重启后为空 + 文案不说话」，且重启在到期之后 |
| 秒数跨过静默期 | A2 的 `seconds` 比静默时长还大 0.7 秒 | 只要求 `> 0` 且 `≥ 重启前`，不等值比较 |

### 反证

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-silence-account-survives-restart.py` | **9/9** |
| `python3 scripts/verify-silence-account-survives-restart.py --blind-state` | **6/9**：A2/A3/B2 红，红在真观测 |

收尾会杀掉自己起的引擎、把探针标成已结束、删状态文件；两条静默都短命，自然过期。

## 静默住在容器里，重部署一次就没了

152~157 量的都是"静默还在那儿"时的行为。这一轮量它的住址：静默只在 Alertmanager 的
`/alertmanager` 里，而镜像自带的 `VOLUME` 是匿名的——`docker rm -f` + `compose up`
会换一块空地板。丢不丢还取决于怎么死：SIGTERM 优雅停会落盘（建完 0.2 秒也保得住），
SIGKILL 直接丢；落过盘的那些换个容器照样在。

改：`deploy/docker-compose.yml` 给 alertmanager 加 `alertmanager-data:/alertmanager`
命名卷和 `stop_grace_period: 30s`，文件末尾加顶层 `volumes:`。

**这一轮没有脚本，也没有 CI 步骤**：唯一能证明它的办法是真 `stop` / `rm -f` / 重建 AM 容器，
这类操作被安全策略按「强制清理与重建容器」拦下。证据是下面这几份手测日志。

### 手测对表

| 日志 | 步骤 | 观测 |
| --- | --- | --- |
| `/tmp/exp158b.log` | 建静默 → `rm -f`（匿名卷）→ `up` | 卷 `37991cd6`→`c5f278ba`；静默 0 条；探针回 active；sink 2 条 |
| `/tmp/exp158d.log` | 命名卷 + `rm -f` → `up` | 卷不变；已落盘那条 `a246fd11` 仍在、仍 suppressed |
| `/tmp/exp158e.log` | `stop`/`start` vs `rm -f`/`up` | 前者静默在；后者丢 |
| `/tmp/exp158f.log` | 建完 0.2 秒就 `docker stop` | 起来后静默仍在（落盘发生在优雅退出那一刻） |

### 三个坑

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 「重部署必丢」太粗 | 已落盘的那条扛得住强杀，丢的只是"上次优雅停之后新建的" | 结论按落盘状态分两半写 |
| `HostConfig.StopTimeout` 取不到 | 新 Docker 放在 `.Config.StopTimeout` | 只能从 `.Config.StopTimeout` 读 |
| `compose up --force-recreate` 不换卷 | 卷名还是原来那串 | 要复现真实重建必须 `rm -f` + `up` |

收尾时手工删掉自己建的静默（`DELETE /api/v2/silence/{id}`，实测 200）、把探针标成已结束。

## 静默的 startsAt 在未来，人以为按住了

152~158 量的都是「静默已经生效」之后。这一轮量它的开头：startsAt 在未来的静默在生效前叫
`pending`，那段时间群里照喊（`/tmp/exp159.log`：t=5/15/40s 全是 pending + 探针 active + 群 1 条；
t=55s 才 active + suppressed）。顺带量出：到期松手也不会再喊一遍——pending 期那一声就是唯一一声。

`scripts/verify-silence-not-yet.py`（10 项，约 2 分钟，自起 sink :9099，只读 AM 的 `/api/v2/*`）：

| 项 | 做什么 | 判据 |
| --- | --- | --- |
| Z | 预检 | 9099 空闲、AM `/-/ready` 200 |
| A0 | 前置 | 本轮探针 0 条、active 静默 0 条、pending 静默 0 条 |
| A1 | 台账如实 | 刚建的那条 `state=pending`（不是 active） |
| A2 | 尺子 | pending 期间探针 active、群已收到 1 条 |
| A3 | 没挂上 | 探针 `silencedBy` 不含它 |
| B1 | 到点生效 | `state=active`、探针 suppressed |
| B2 | 生效不补发 | 群里仍是 1 条 |
| B3 | 到期收尾 | `state=expired`、探针回 active、群仍是 1 条 |
| C1 | 对照 | `startsAt=now` 那条立刻 suppressed、群 0 条 |
| D1 | 审计 | `pending_silences()` 点名 60 秒后生效的靶子，active 的不在名单里 |

### 实测对表

`/tmp/ny159b.log`（30 秒后生效、持续 20 秒）：

| 时点 | 观测 |
| --- | --- |
| 建完 3 秒 | `68a62cbd` state=pending、探针 active、群 1 条、silencedBy 为空 |
| 35 秒后 | state=active、探针 suppressed、群仍 1 条 |
| 到期后 | state=expired、探针回 active、群仍 1 条 |
| 对照 | `b90ecaf5`（startsAt=now）立刻 suppressed、群 0 条 |
| 审计 | 靶子 `fb176865`（60 秒后生效）被点名，active 的 1 条不在名单 |

### 三个坑

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 注入后只等 3 秒 | group_wait 10 秒没到，`sink=0` 被当成没喊 | `wait_until(sink_hits>=1, 25)` |
| 第一次到当补发 | B2 基线取 0，生效后变 1 就红 | 基线取已稳定到过的值 |
| 以为到期再喊 | B3 期望 `hits+1`，实测一直 1 | 判据改成「仍是 1 条」 |

### 反证

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-silence-not-yet.py` | **10/10** |
| `python3 scripts/verify-silence-not-yet.py --blind-hold` | **6/10**：A1/B1/B3 红（静默没建上、探针一直 active），C1/D1 照绿 |

`--audit-only` 是秒级台账巡检：默认只点「600 秒内要生效」的 pending 静默，给值班拦填错。
收尾用 `DELETE /api/v2/silence/{id}` 删掉自己建的三条，并把探针标成已结束。

## 别人的恢复页混进了我的日志（取块按记号，不按「最后一个」）

CI run `52683180335` 第 33 步红了，注解只有一句：

```
E 恢复页不对 — 时间=2026-12-30 13:19:02（北京时间） 持续在不在=False
```

`13:19:02` 是 AM 里一条**真实**告警的时间，不是脚本推的探针（探针写死 `2026-12-21 15:06:23`）。
两头凑出来的：探针 labels 借用了真实服务的名字（与真实告警同 fingerprint），而取块用的是
「日志里最后一个【告警恢复】」——脚本于是读到 AM 补投进来的别人那页。

改：探针 `instance=time-format-probe:tf<pid>` 带本轮记号；`pick_block(text, marker, tag)`
从后往前只挑含记号的页，`wait_block(marker, tag)` 等它出现，等不到返回空（明确报红）。

### 九项门禁

| 项 | 判据 |
| --- | --- |
| A | 适配器起来了，且 9100 上应答的就是这次起的进程 |
| B | firing 页「开始于」不是裸 RFC3339（不含 T、不以 Z 结尾） |
| C | firing 页时刻 `2026-12-21 15:06:23` = `07:06:23Z + 8h` |
| D | firing 页写明时区（北京时间 / UTC+8） |
| E | resolved 页时间同样正确，且「持续」仍是 `1 分 30 秒` |
| H1 | 纯函数：别人的页在我方页前后各夹一段，只挑到我方那块 |
| H2 | 实跑：往日志末尾再写一页别人的恢复页，挑到的仍是我方那条 |
| F | `TZ=UTC` 起适配器，输出仍是 `15:06:23`（不跟进程时区漂） |
| G | 负向：裸 `2026-12-21T07:06:23` 喂给判据必须判红 |

### 实测

| 跑法 | 结果 |
| --- | --- |
| 主路 `python3 scripts/verify-alert-time-format.py` | 9/9（`/tmp/tf4.log`） |
| 反证：`pick_block` 退成「取最后一块」 | 7/9，红在 H1 / H2（`/tmp/tf4blind.log`） |

反证的做法：复制脚本副本，把 `pick_block` 的记号过滤删掉（等价旧逻辑），其余不动。

### 两个坑

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 探针借真实服务的名字 | 与真实告警同 fingerprint，AM 一补投日志就混 | 探针 instance 带本轮 pid 记号，取块只认记号 |
| 反证放错位置 | 噪声只塞在我方页**之前**时，旧逻辑照样绿（最后一块仍是我方） | 噪声必须放在我方页**之后**再挑一次 |

不碰任何容器、不连 webhook：脚本自己起 `alert-forward.py --dry-run` 监听 9100，跑完自己关。

## 群里的条数是不是真的（先证明接收端记账，再数几条）

152~160 的判据全是「群里收到几条」，而这些数字来自 `alert-sink.py` 写下的 jsonl。
本轮本机撞上：探索脚本在 `/tmp`，`__file__` 往上推两级把仓库根算成 `/`，sink 路径变成
`/scripts/alert-sink.py`，进程秒退、一个字没写；脚本读「jsonl 几行」得 0，于是
「静默期没声 / 到期没补 / 新告警没带出来」三组结论全是假绿。

所以判「几条」之前先做正面控制：推一条带本轮记号的探针，**等 jsonl 里真出现它**。

### 八项门禁

| 项 | 判据 |
| --- | --- |
| A1 | `GET /` 自报 pid == 我起的进程，records=0 |
| A2 | 正面控制：推一条 → jsonl 真多一行 |
| A3 | 再推一条 → 账本继续涨 |
| B1 | 哑 sink（端口通、回 200、不写盘）→ 控制必须失败 |
| B2 | 哑 sink 自报 records=999、实际 0 行 → 不许信自报 |
| C1 | 端口上的 pid 与自报 pid 对不上 → 控制必须失败 |
| D1 | `--out` 指到不存在的目录 → 起不来，控制必须失败 |
| E1 | 静态审计：起 sink 但没正面控制的脚本（`--strict` 才判红） |

### 实测

| 跑法 | 结果 |
| --- | --- |
| 主路 `python3 scripts/verify-sink-selfcheck.py` | 8/8（`/tmp/ss-main.log`） |
| 反证 `--blind-control` | 6/8，红在 B1/B2（`/tmp/ss-blind.log`） |
| 反证 `--strict` | 7/8，红在 E1（`/tmp/ss-strict.log`），列出 19 个待接线脚本 |

### 三个坑

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 脚本放 /tmp 后 `__file__` 推根 | 根算成 `/`，sink 路径 `/scripts/alert-sink.py`，进程秒退 | ROOT 写死成仓库绝对路径，或放回 `scripts/` 下跑 |
| 端口通就当起来了 | 端口通但进程已退（上个实例残留） | 端口通 + `port_pid() == proc.pid` 双判 |
| `global` 漏写 | `DUMB.shutdown()` 报 UnboundLocalError | `run()` 开头 `global DUMB` |

不碰容器、不连 AM、不连真群：只在本机起两个 HTTP 端点（真 sink 与哑 sink），端口默认 9098。

## 尺子得每个脚本自己带（`sink_guard` 接线与静默自清）

161 把「先证明接收端在记账」立成了一项门禁，但那套动作只写在
`verify-sink-selfcheck.py` 自己身上；真正靠条数下结论的 152~157 静默脚本仍在裸数。

本轮把它抽成模块，接到四个静默主线脚本上，并在接线之后**串行跑**时才暴露的第二个问题：
脚本自己建的静默没人删。

### 一、`sink_guard.ensure()` 接在起完 sink 之后

用法就一行（放在各脚本 `start_sink()` 的 `return proc` 之前）：

```python
sink_guard.ensure(ARGS.sink_port, ARGS.out, log_hint=ARGS.sink_log)
```

它推一条 `alertname=YichenSinkGuard`、`instance=sink-guard:<pid>-<n>` 的哨兵，
**等 jsonl 里真出现这个记号**才放行；等不到就 `raise SystemExit`（整脚本判红，
而不是带着假数往下跑）。哨兵的 `alertname` 是独立的，各脚本按自己的 tag 过滤计数，
所以「群里几条」不受影响——实测 jsonl 里多出 1 行哨兵，8/8、10/10 照旧。

`GET /` 自报的 pid / out 只用来对账，**不作为已记账的证据**（161 的 B2 就是照这个造的）。

### 二、自己建的静默，收尾自己删

这几个脚本建静默时 `endsAt` 给的是 900 秒，收尾只把探针标成已结束。于是：

```
[FAIL] A0 前置不干净 — 探针=None active 静默=1 pending 静默=0
```

红的是**后一个**脚本，脏的是前一个：那条静默会在 AM 里 active 一刻钟，这 15 分钟里
任何人读基线都会看到「凭空多出一条静默」，而它会按住别人的告警。到期自然过期不算收尾，
因为它盖住的那 15 分钟已经发生了。

改法与 159 的 `not-yet` 一致：建的时候把 `silenceID` 记进 `SILENCES`，收尾
`DELETE /api/v2/silence/{id}` 并打印 HTTP 码。

### 反证与实测

| 跑法 | 结果 |
| --- | --- |
| 四个脚本接入后各自单跑 | 8/8、8/8、10/10、8/8 |
| `sink_guard` 正反（哑端点 vs 真 sink） | 2/2：哑端点 `SystemExit`「尺子自证失败」，真 sink 通过且 jsonl +1 行 |
| 反证：静默不删，scope → not-yet 串行 | not-yet 9/10，红在 A0「active 静默=1」 |
| 修好之后同样串行 | scope 8/8 且收尾删静默 → not-yet 10/10，`[FAIL]` 计数 0 |

反证是真实撞上的：同一对脚本、同一顺序，只差「收尾删不删静默」。

### 顺带收紧的两处

- `verify-sink-selfcheck.py` 的 E1：只算命令行里真出现 `alert-sink.py` 且用 `Popen`
  拉起的脚本；正面控制认 `sink_guard.ensure(` 或 `count_tag(`。现在 `--strict` 报
  「19 个真起 sink 的脚本里 14 个没接线」。
- `verify-silence-swallows-recovery.py` 的 `--control-wait` 默认 40 → 60 秒：C1 对照组
  要等 AM 把 resolved 推出来，40 秒压在 `group_wait 10s` + `group_interval 30s` 边上，
  本机偶发 C1 只收到 firing 一条。

### 两个坑

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 串行跑互相污染 | 前一脚本的静默还没过期，后一脚本 A0 判「基线不干净」 | 收尾 DELETE 自己建的静默，别指望自然过期 |
| 哑端点收了却不断言 | 端口通、回 200、不写盘 → 若尺子只看 HTTP 码就放行 | 只认「jsonl 里出现本轮记号」 |

只动本机 AM 的 `/api/v2/*`（建/删静默、注入与收尾探针）与本机起的 sink，不改配置、不碰容器。

## 欠账登记成明账，门禁只许收紧（E1 的两段判据）

E1 的判据是「起了 sink 却没有正面控制」。直接把它变成硬门禁，现状就红（14 个已知欠账），
红的信号立刻贬值；只列出又对新增脚本毫无约束。所以把欠账立成明账。

### 判据

| 情形 | 判定 |
| --- | --- |
| 没有欠账 | 绿（全都有） |
| 欠账全在 `KNOWN_UNGUARDED` 里 | 绿，文案写明「N 个在明账里，0 个不在」 |
| 出现名单外的欠账 | 红（`--strict`），点名那个文件 |

CI 的第 60 步跑 `--strict`，并额外断言日志里出现 `个在明账里，0 个不在`：把明账删空
会让 E1 与这句同时炸，堵住「把红线删掉」这条捷径。

### 三个反向验证

| 跑法 | 结果 |
| --- | --- |
| `--strict`（明账完整） | 8/8，E1「19 个起了 sink，14 个还没有正面控制（14 个在明账里，0 个不在）」 |
| `--strict --blind-ledger`（明账清空） | 7/8，E1 红，逐个点出 14 个 |
| 临时放一个「起 sink、不推哨兵」的脚本再 `--strict` | 7/8，E1 红：「20 个起了 sink，15 个还没有正面控制（14 个在明账里，1 个不在）：不在明账的 zz-unguarded-probe.py」，跑完即删 |

第三条才证明它的用处：名单外的**新**欠账会被当场抓住。第一条是明账把旧欠账变成
可接受的绿，不是「恰好都接上了」——旧代码原本就是红的。

### 接线的顺序

`KNOWN_UNGUARDED` 里每接好一个就删一个名字，只许减不许增。接线时注意各脚本
`start_sink()` 形态不同（`(out, log)` / `(out)` / `(port, out, log)` / 内联 `Popen`），
接完要跑一遍确认哨兵行不污染该脚本自己的 `sink_hits(tag)` 计数。

## 接线不只是加一行（哨兵会被「数总行数」的判据数进去）

`ensure()` 一插完，哨兵就落在同一个 `--out` 里。按记号过滤的判据（`instance == 本轮记号`）
不会匹配它；直接读「落盘几行 / 几页」的判据会——这也是清账时要先看每个脚本「怎么读」的原因。

### 读法对着接线点看

| 脚本 | 读法 | 要不要 `strip_guard` |
| --- | --- | --- |
| `verify-alert-for-window.py` | `records_for_us()` 按 `instance == INSTANCE` 过滤 | 不要 |
| `verify-alert-grouping.py` | `load_records()` 读所有行 | 要 |
| `verify-alert-grouping-resolved.py` | 同上 | 要 |

### 实测，以及一条「反证不成立」

| 跑法 | 结果 |
| --- | --- |
| `verify-alert-grouping.py`（接线 + strip） | 6/6 |
| 把 `strip_guard` 退成 `return records` 再跑 | **也是 6/6** |
| `strip_guard` 纯函数：3 行里塞一条哨兵 | 3/3：剔完剩 2 行、正常两行都在、空列表不炸 |

第二条是关键：不过滤也不红，说明 grouping 现在的判据（按 fingerprint / 页数结构比）
本来就不受那条哨兵影响。所以 `strip_guard` 是**防御件**，不是修了一个现存 bug——
写进文档、不假装它救了什么。它的价值在「谁哪天把这里改成数总行数」。

### 本机跑不了的那两个

`verify-alert-for-window.py` 要 `yichen-cloud-product-service-1` 在跑、
`verify-alert-grouping-resolved.py` 要真停/真起 order 与 payment 容器——
这两个在本机缺真实容器栈，只能靠 CI 的对应步骤验证。清账时不要因为「本机跑不动」
就把它们从明账里删掉：接线对不对由 CI 说话，不是由本机跑没跑说话。

## 自证会占用时间窗：按时间测的判据要选对「零点」

`verify-alert-delivery-retry.py` 的 E 项测「接收端起好后多久收到补投」。第一版把
`started_at` 取在 `ensure()` 之后，实测得到 **−1 秒**：

```
[PASS] E 补投延迟在门槛内 — 接收端起好后 -1 秒收到（门槛 100 秒）
```

原因是自证本身要推一条哨兵、等它落盘（最长 5 秒），AM 的补投在这段窗口里就完成了；
零点被往后挪，延迟自然成了负数。判据是 `-5 <= lag <= 100`，−1 只是险过。

正确写法：零点取在「接收端真的起好」那一刻，自证放在它后面。

```
started_at = datetime.now()
sink_guard.ensure(SINK_PORT, out=str(out_path), proc=sink_proc)
```

于是自证耗时落在「已起好」这一侧，E 变成 +6 秒（含自证窗口）。

判断标准：凡是 `lag = 事件时刻 − 零点` 的判据，先问一句「自证插在零点哪一侧」。
插在后面，lag 只多不少；插在前面，lag 会偏负，而下限往往只有几秒。

```
python3 scripts/verify-alert-delivery-retry.py            # 7/7，A/B/C/F 先跑，D 段起接收端
SINK_GUARD_FORCE_FAIL=1 python3 scripts/verify-alert-delivery-retry.py   # rc=1，9099 空闲
```

## 有的清账要先把业务栈拉起来（蒙眼那一路）

清账清到 `verify-alert-blind.py` 时，前七笔的经验不再适用：它要求
`up{instance="user-service:8201",job="yichen-services"} == 1`，光起接收端没用。

最小依赖集（`depends_on` 会带出 redis）：

```
cd deploy && docker compose up -d mysql nacos user-service
curl -s 'http://127.0.0.1:9090/api/v1/query?query=up{instance="user-service:8201",job="yichen-services"}'
```

`up=1` 再开跑，否则脚本自己会 `SystemExit`（`现在 up 不是 1，先把它跑起来再测`）。

判据全都按 `instance` 过滤，哨兵进不去；脚本起完接收端 15 秒后还会清空落盘，所以
`ensure()` 只影响「起没起来」这件事，不影响条数。

```
python3 scripts/verify-alert-blind.py --yes          # 7 项；会 pause user-service 与 Prometheus
SINK_GUARD_FORCE_FAIL=1 python3 scripts/verify-alert-blind.py --yes   # rc=1，9099 空闲，两个容器都没被 pause
```

反证这一条要特别看：失败发生在 A 段之前，所以 `prometheus` 与 `user-service` 应当仍是
`Paused=false`；跑完各自 `docker inspect -f '{{.State.Paused}}'` 确认一次，别把「尺子红」
和「环境被留在暂停态」混成一件事。

跑完把起过的容器停回去（mysql / nacos / redis / user-service），保持进入本轮时的状态。

## 接收端不光是被测对象，它自己也是尺子（心跳那一路）

`verify-alert-watchdog.py` 的 C1/C2 数 `:9101` 上的心跳条数与新鲜度，C3 数 `:9099` 上
「心跳 0 条」。这两个接收端哑掉时，红绿都会说反话：

- `:9101` 哑 → C1 报「心跳没来」，把一个接收端故障说成链路故障；
- `:9099` 哑 → C3 读到 0 行，漂亮地绿——161 的假绿形态。

所以两条 `ensure()` 各紧跟自己的 `start_sink()`：

```
beat_proc = start_sink(ARGS.beat_port, ...)
sink_guard.ensure(ARGS.beat_port, out=ARGS.beat_out, proc=beat_proc)
sink_proc = start_sink(ARGS.sink_port, ...)
sink_guard.ensure(ARGS.sink_port, out=ARGS.sink_out, proc=sink_proc)
```

判据不吃哨兵：`heartbeats()` 只认领 `alertname=YichenWatchdog` 且 instance 为空；
脚本在起完 18 秒后还会把两个落盘文件清空。

### 有 finally 兜底的脚本，`proc=` 是第二道保险

同一轮量了一次差别：把顺序改成「两个接收端都起完再验」，再跑
`SINK_GUARD_FORCE_FAIL=1`，**同样不留孤儿**——因为这个脚本自带
`finally: stop_sinks()`；165 里那五个脚本没有兜底，才一次留下 5 个占着 9099 的孤儿。

结论：清账时先 grep `finally`，再决定 `proc=` 是「必需品」还是「保险」。两种都该传，
但别把「已经不会漏」的地方当成 bug 去反复改。

```
python3 scripts/verify-alert-watchdog.py --yes                       # 12/12，会 pause/unpause Prometheus 105 秒
SINK_GUARD_FORCE_FAIL=1 python3 scripts/verify-alert-watchdog.py --yes   # rc=1 且 9099/9101 都空闲
```

## 接线之前先看它自己有没有「等端口」（链路覆盖）

`verify-chain-coverage.py` 的 `start_sink()` 原来只 `Popen` 就返回：它后面靠
`wait_for(sink_alerts)` 慢慢轮询，从来不需要「接收端起来了」这件事被确认。接上尺子以后
第一次跑就红：

```
尺子自证失败：9099 上问不到 sink（端口没起？看 sink 日志）
```

尺子一进门就问 `GET /`，撞上空窗就判红——报的是「起晚了」，不是「哑了」。

所以接线前要先确认目标脚本「端口已归自己」：

```
snap = sink_guard.health(port)
if snap and snap.get("pid") == proc.pid:   # pid 对上才算归自己
```

`start_sink()` 里补了这段等待（最多 10 秒，进程先退就把退出码与日志路径打出来），
之后 D1 才有意义。

另一个坑是基线：D1 要等 `AM` 里那条 `YichenAlertForwardDown` 清掉，才能说「这次的
`startsAt` 是 kill 引发的」。`am_has()` 读不到时返回 `None`、判据要的是严格 `False`，
所以 AM 掉线时脚本会红——这是对的，不要改成「读不到就当没有」。

```
python3 scripts/verify-chain-coverage.py --static-only   # 6/6，几秒
python3 scripts/verify-chain-coverage.py                 # 7/7，要 Prometheus + AM 都在
SINK_GUARD_FORCE_FAIL=1 python3 scripts/verify-chain-coverage.py   # rc=1 且 9099/9100 都空闲
```

跑完查三件：`lsof -nP -iTCP:9099 -sTCP:LISTEN` 为空、`9100` 为空、
`ps -ax | grep -c "[a]lert-sink.py"` 为 0。

## 改配置的脚本：先带着尺子把接收端验一遍（配置守卫）

`verify-alertmanager-config-guard.py` 会原地写坏 `alertmanager.yml` 再 reload，动手前先起
接收端——它会**杀掉 9099 上现有的 sink**（既有行为，独占端口）。接线点在"端口确实归自己"
之后：`reply["pid"] == proc.pid` 时推哨兵，`ensure()` 返回即代表这个接收端真在记账。

判据是按 `alertname` 找探针（`saw_alert`），哨兵叫 `YichenSinkGuard`，不会混进去。

跑完要看两件事：

```
python3 scripts/verify-alertmanager-config-guard.py    # 6/6，rc=0
git status --short deploy/alertmanager/alertmanager.yml # 必须是空的（sha 回 49cb3d1f）
```

## 判据自己有记号时，接线不用加过滤（一次故障风暴）

`sink_records(out, run)` 只数 `labels.run == 本轮记号` 的行，所以哨兵落进去也数不着。
这一类接线只加 `ensure(..., proc=proc)`，不加 `strip_guard`/`is_guard_line`。

别用"看着像"来判断，要真数一遍：

```
python3 scripts/verify-alert-storm.py --keep-logs    # 9/9
# 然后数 /tmp/yichen-storm.jsonl：总行 64、YichenSinkGuard 1 行、
# run=storm-split-XXXX 恰好 30 行、run=storm-merge-XXXX 恰好 30 行
```

哨兵在文件里（1 行），而 A2=30、D2=1 一个没变——这就是"挡它的是判据、不是事后剔除"的
证据。

## 起完要等它 listen，接完要知道它不能连跑（账本自己哑了）

两个坑，都是清账时实测撞出来的，跟"接线加一行"的直觉相反。

### 一、`Popen` 之后不能立刻 `ensure()`

```
尺子自证失败：9099 上问不到 sink（端口没起？看 /tmp/yichen-sink-liveness.log）
```

`Popen` 返回时端口还没 bind。正确顺序是：先轮询 `GET /` 直到 `pid == proc.pid`，
再推哨兵。这一条对所有"起完就地自证"的脚本都适用（轮转脚本里也有同样的等待，
只是它原来就有）。

### 二、这个脚本不能连跑，两次之间要空 10 分钟

| 跑法 | B1 | D1 | 说明 |
| --- | --- | --- | --- |
| 干净环境 | PASS | PASS | 8/8 |
| 隔 2 分钟接着跑 | FAIL：WriteFailing=True | FAIL：群里=0 | 上一轮的 3 次写失败还在 `increase[10m]` 里 |
| 隔 10 分钟再跑 | PASS | PASS | 8/8 |

第二行是两个原因叠在一起：写失败进了 10 分钟 increase 窗口（B1 阶段规则已 firing），
而 AM 的 `repeat_interval: 1h` 让 D1 阶段不再新投一条（`BOT.hits` 增量为 0）。**都是脚本
自己的上一轮留下的**，别误判成被测组件坏了。CI 每次都换 runner，不受影响。

### 三、留白要写清理由

`start_sink(..., guard=True)` 里 D1 传 `guard=False`：那条用例的前提是"新账本、计数从零起"。
实测把它接上也 8/8（只是 `Δrequests` 3 → 7），所以这是**留白不是修 bug**——写清楚，
免得后面的人一看到 `guard=False` 就当成漏接。

## 尺子插进去，行数判据会不会差一条（接收端轮转）

清账时先看判据吃的是什么，再决定怎么接线——`ensure()` 会往脚本自己的 `--out` 里塞一条
哨兵，**读所有行/行数的判据会实实在在地多一条**。

`verify-alert-sink-rotate.py` 就是这种：分片行数之和必须等于发出的条数。

- 按记号过滤的判据（`instance == 本轮记号`）：不用管；
- 读成 dict 再数的判据：`sink_guard.strip_guard(records)`；
- 直接读成**行字符串**的判据：`sink_guard.is_guard_line(line)`（解一行 JSON，按
  `payload.alertname == YichenSinkGuard` 认；解不开的行当普通行，坏行另有判据）。

### 两个方向都跑

| 跑法 | A3 | C1 | F1 | 结果 |
| --- | --- | --- | --- | --- |
| 接线 + 剔哨兵行 | 60 行 | 30 行 | 20 行 | 6/6，rc=0 |
| 把行过滤退回去 | 61 行 | 31 行 | 21 行 | 3 项红，rc=1 |

反证要真的红——如果退回去还是绿，那这道过滤就是防御件，得如实写清楚（第一百六十四轮
的 grouping 就是这种情况）。

### 顺带过 165 的门

```
SINK_GUARD_FORCE_FAIL=1 python3 scripts/verify-alert-sink-rotate.py   # rc=1，9330 不许被占
```

`ensure()` 在这个脚本里是放在 `start()` 内部的，所以 `proc=proc` 的写法在"起完就地自证"
这种形态下也要能收掉自己起的那个 sink。

### 明账联动

接完线要把名字从 `KNOWN_UNGUARDED` 里删掉，并跑 `verify-sink-selfcheck.py --strict`：
应当打「19 个脚本起了 sink、N 个在明账里、0 个不在」。

## 尺子响的那一路（`SINK_GUARD_FORCE_FAIL` 与「响的时候不许留垃圾」）

前面几轮验的都是「尺子不响」：推一条哨兵、等它落盘、然后开始数条数。尺子**真响**的时候
（sink 不记账）脚本会不会红，一直没人验——接线可能白加。

### 开关

```
SINK_GUARD_FORCE_FAIL=1 python3 scripts/<脚本>     # ensure() 在推哨兵之前直接 SystemExit
```

它不是削弱尺子，而是让「尺子响 → 脚本红」这条路径可复现。五个已接线的脚本实测
全部 rc=1、各打一条「尺子自证失败」，而不是继续往下数条数。

### 响的时候不许留孤儿

第一版实现直接把 `SystemExit` 从脚本中间抛出去，脚本自己的 `stop_sink()` 根本没跑：

| 跑法 | 结果 |
| --- | --- |
| 五个脚本各强制失败一次（修前） | 5×rc=1，**留下 5 个占着 9099 的孤儿**，逐个 `lsof`+`ps` 确认后手清 |
| 同五个脚本同顺序（修后：`ensure(..., proc=proc)`） | 5×rc=1、5 条尺子文案，**每次跑完 9099 都是空的** |

放到 CI 里的差别很实际：修前一步尺子响，后面每一步都以「9099 被占用」红，真根因只有第一处。

### 正路回归

改了失败路径之后要把正路再跑一遍，别把「收尾」写成「总是 kill」：

- `verify-alert-grouping.py` → 6/6
- `verify-alert-silence.py` → 8/8
- 跑完 `lsof -nP -iTCP:9099 -sTCP:LISTEN -t` 为空

## 升级进程自己挂了，谁去喊人

`E1` 只验了规则 `YichenAlertEscalatorDown` **在**、带 `bot="true"`——静态的"它应该响"。
`verify-alert-escalator-liveness.py` 验它**真响**：kill 掉自己起的 escalate，
`up{job="alert-escalate"} == 0` 持续 1 分钟 → AM → 群。

| 项 | 做什么 | 判据 |
| --- | --- | --- |
| A0 | 起 escalate | `/metrics` 读得出、`polls_total >= 1` |
| A1 | Prometheus 抓到了 | `up == 1` |
| A2 | 旧账先消掉 | `firing` 消失且 AM 空（130 秒） |
| B1 | 反证：不杀就不响 | 75 秒内 `firing` 空、AM 空、群里增量 0 |
| B2 | 杀掉它 | `up=0` → `firing` → AM 1 条 → 群里增量 ≥1 |
| C1 | 拉回来 | `up=1` 且 `firing` 消失（110 秒） |

### 三个必须知道的时序（实测对表）

`9103` 平时没人跑，所以开工时这条规则**已经在响**（`up=0`、ALERTS 1 条、AM 1 条 active）。
A2 就是为这个补的——不先等它自己 resolved，"杀了之后响了"证明不了任何事。

kill 之后：

| t+ | `up` | `ALERTS{alertname}` | `ALERTS{...,alertstate="firing"}` | AM |
| --- | --- | --- | --- | --- |
| 10s | 0 | 1 | 0（pending） | 0 |
| 60s | 0 | 1 | 1 | 0 |
| **70s** | 0 | 1 | 1 | **1（active）** |

所以判据必须带 `alertstate="firing"`，AM 的等待窗口要按 70 秒给——`ALERTS` 在 pending
时就有一条，只数条数会把 pending 当"响了"。

还有一处：A2 里旧告警 resolved 时适配器会发"恢复"消息（`send_resolved: true`），文案
同样带「没人升级了」，而且会在 AM 的 `group_interval` 里排队，A2 判完之后才到群里。
取群消息基线前要先等**静默 30 秒**，否则 B1 会红在"恢复消息来得晚"上。

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-alert-escalator-liveness.py` | **6/6**，B2 打"up 变 0 → ALERTS 进 firing → AM 里 1 条 → 群里真收到 2 条" |
| 加 `--blind-kill` | **5/6，只 B2 红**（不杀就什么都没发生） |

脚本**只 kill 自己 `Popen` 出来的那个 pid**，绝不 pkill、绝不按端口杀别人的进程
（137 的规矩）。端口被占时直接红并提示"自己看清楚是谁占的"。

## 升级记账要跨重启

147 的"每级各喊一次"只在内存里。进程一重启，AM 里还 active 的告警从第 0 级重新爬，
**已经喊过的会被再喊一遍**（本机实测：第一进程 2 声，kill 再起后 27 秒又喊一声二级）。

| 参数 | 默认 | 作用 |
| --- | --- | --- |
| `--state-file` | 空 | 账落哪个文件；空 = 只存内存（147 的行为） |
| `--state-ttl` | 86400 秒 | 文件超过这么久没更新，整份不读 |
| `--blind-state` | 关 | 反证：不读不写 |

跟踪表的键是 `fingerprint@startsAt`——同一 fingerprint 恢复后又响是**新的一次故障**，
不许继承旧级数。写盘是原子写（`.tmp` + `os.replace`），只存 `level > 0` 的条目，
写在 `LOCK` 外面（`save_state()` 自己会拿锁）。读不出来或写失败只记 `stateErr`，
升级照发：方向是"读不出来就多喊"，不会少喊。

### D5（`verify-alert-escalation.py` 第 13 项）

同一份「刚开始」的载荷、同一个状态文件，起三次（`--after 5 --after2 20`）：

| 波次 | 起法 | 期望 |
| --- | --- | --- |
| W1 | `--state-file state.json` | 2 声（一级 + 二级） |
| W2 | 同参数（重启） | **0 声**，`level == 2`，`stateRestored > 0` |
| W3 | 同参数 + `--blind-state` | **≥1 声** |

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-alert-escalation.py` | **13/13**，D5 打"第一波 2 声；重启读回 20 条账、still 第 2 级、又喊 0 声" |
| 加 `--blind-state` | **12/13，只 D5 红**（第二波 1 声、恢复 0 条） |

W3 是这一项的骨架：只测"W2 没喊"会假绿——W2 任何原因不喊（进程没起来、AM 读不到、
载荷早过期）都算过。W3 证明"同一份载荷、同一个文件，不读账就一定会重喊"。

## 喊了一次还是没人管，就再喊一声

135 的升级只喊一声：同一个 fingerprint 只升级一次（B2）。那一声如果也没被看见，
后面就再没有任何动作。147 加了第二级 `--after2`，第二级是**另一句话**
（`【二次升级】`），不是把第一页再发一遍——同一页被淹的地方，第二页会照样被淹。

| 参数 | 默认 | 作用 |
| --- | --- | --- |
| `--after` | 600 秒 | 第一级门槛 |
| `--after2` | 0（不设） | 第二级门槛；`0` 或 `<= --after` 当没配，行为与 135 完全一致 |
| `--blind-level2` | 关 | 反证：回到"升一次就完" |

判据：`next_level(age)` 每轮算一次 `want`，`want <= level` 就跳过——**每级各喊一次**，
不是每级每轮喊。`level` 只升不降；恢复清账整条删掉，再响从第 0 级重来。
新指标 `yichen_alert_escalation_level2_total`（二次升级次数）、
`yichen_alert_escalation_max_level`（当前最高级）；`/status` 每项多 `level` /
`level2At` / `escalatedAgeSeconds`。

### D4（`verify-alert-escalation.py` 第 12 项）

同一份「刚开始」的告警，门槛压到 5 秒 / 20 秒，两个 `--dry-run` 实例成对反证：

| 实例 | 起法 | 期望 |
| --- | --- | --- |
| P | `--after 5 --after2 20` | 约 20 秒后 `level == 2`、`level2At` 有值、日志有「二次升级」 |
| Q | 同参数 + `--blind-level2` | 30 秒后 `level == 1`、`level2At == 0`、日志一次「二次升级」都没有 |

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-alert-escalation.py` | **12/12**，D4 打"配了两级时 20.3 秒喊到第 2 级；关掉到 29.5 秒还停在第 1 级" |
| 加 `--blind-level2` | **11/12，只 D4 红**（P 也退化成一级） |

### 这条反证自己假绿过一次

第一次跑 `--blind-level2` 出来的是 **12/12 全绿**，两个原因叠在一起：

1. 判据只写了 `lp_item and ...`——`lp_item` 是"跟踪到了"就为真，P 停在一级也照样过；
2. 两个实例日志用 `append` 打开，上一轮残留的「二次升级」还在文件里，`in lp_text` 为真。

改成 `lp_level == 2 and lp_at`（必须真到第 2 级）并在起实例前删掉日志文件，才红成 11/12。
**反证的第一条要求是它自己会红**：只看"日志里有这行"和"跟踪到"，等于把 143/145
反复讲的"假绿"再犯一次。

## 起算点是「故障开始」，不是「for 满足」

`startsAt` 是 Prometheus 在**规则 `for` 满足那一刻**打的，不是故障发生的时刻。
本机 11 条实测：`startsAt − activeAt` 精确等于规则的 `for`（都是 60 秒），
`for: 0` 的心跳这条为 0——所以差值来自 `for`，不是时钟。

| 参数 | 默认 | 作用 |
| --- | --- | --- |
| `--rules-interval` | 60 秒 | 多久刷新一次 `alertname → for` 的表 |
| `--blind-for` | 关 | 反证：不加 `for`，回到 145 的行为 |

判据：`age = now - startsAt - skew + for_of(alertname)`。查不到规则按 0 加并计
`forUnknown`（`/status` 可读）——不猜、不默认 60。AM 不转发 `activeAt`，只能翻译回去。

### D3（`verify-alert-escalation.py` 第 11 项）

同一份 `startsAt` 在 10 秒前的载荷（`YichenServiceDown`，规则 `for: 60s`），阈值 30 秒：

| 实例 | 起法 | 期望 |
| --- | --- | --- |
| P | 默认（读规则表） | `escalatedAt > 0`（10 + 60 = 70 > 30） |
| Q | `--blind-for` | `escalatedAt == 0`（10 < 30） |

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-alert-escalation.py` | **11/11**，D3 打"按 72.7 秒升了；不加只算 21.7 秒、没升" |
| 加 `--blind-for` | **10/11，只 D3 红**（P 规则表 0 条、Q 算成 21.0 秒） |

D2 的两个实例都带 `--blind-for`（D2 只测钟差），D3 的两个实例只差 `--blind-for`。
不拆的话 D2 的载荷会因为 `+60` 变成 `70 > 30` 而假绿/假红——反证开关只该影响被反证的那条判据。

## 升级判据的尺子（`alert-escalate.py`）

`age = now - startsAt` 跨两台机器的钟：`startsAt` 是 Prometheus 打的，`now` 是本机的。
145 起它自己带尺子。

| 参数 | 默认 | 作用 |
| --- | --- | --- |
| `--prom` | `http://127.0.0.1:9090` | 校准源 |
| `--calibrate-interval` | 60 秒 | 多久量一次 |
| `--calibrate-stale` | 300 秒 | 超过多久没更新就按"不知道"算（**不判 alarm**，只降级） |
| `--skew-slack` | 5 秒 | 两台机器最长差多少；不知道时按它取上界 |
| `--blind-calibrate` | 关 | 反证：不校准 |
| `--inject-skew` | 无 | 反证：判据按这个钟差算（`SKEW_REAL` 不变） |

判据：已知 → `age = now - startsAt - skew`；不知道 → `age = now - startsAt + slack`。
方向是设计出来的：升级的误判代价不对称，多喊一声可恢复，漏掉一条 10 分钟没人管的告警不行。

### D2（`verify-alert-escalation.py` 第 10 项）

独立实例 `:9105`（`--after 30 --dry-run --calibrate-interval 5`），同一份"40 秒前"的载荷：

| 实例 | 起法 | 期望 |
| --- | --- | --- |
| P | 默认校准 | `/status` 里该 instance 的 `escalatedAt > 0`（40 > 30） |
| Q | `--inject-skew 30` | `escalatedAt == 0`（40 − 30 = 10 < 30） |

| 命令 | 期望 |
| --- | --- |
| `python3 scripts/verify-alert-escalation.py` | **10/10**，D2 打"按 41.8 秒升了；改成 +30 后只算 20.9 秒，没升" |
| 加 `--blind-skew` | **9/10，只 D2 红**（Q 算成 51.3 秒也升了） |

`:9105` 要连起两个实例，端口释放靠 socket 探测等（`esc2_gone()`），不靠 sleep 赌。

## 看门人的尺子得自己带

143 给 guard 的判据补了钟差，可 guard 原本连一个 Prometheus 地址都没有——那个 `SKEW`
是拍的 0。给它量钟差的人，正是它要保护的那个 Prometheus。

| 参数 | 默认 | 作用 |
| --- | --- | --- |
| `--prom` | `http://127.0.0.1:9090` | 校准源；量不到就保留旧值 |
| `--calibrate-interval` | 60 秒 | 后台线程多久量一次 |
| `--calibrate-stale` | 300 秒 | 校准值多久没更新就判 alarm |
| `--blind-calibrate` | 关 | 反证用：不校准，看它会不会装正常 |
| `--inject-skew` | 0 | 反证用：强行给判据灌一个钟差 |

判据链：`gap = 现在 - 评估时刻 - skew`，且**校准过期优先于新鲜度**——
"我不知道两台机器差多少"比"心跳看起来挺新"更要紧。规则只在"曾经成功校准过"之后
才生效，Prometheus 从没就绪的机器上不会一启动就报警。

### D3（`verify-alert-guard-liveness.py` 第 11 项）

独立实例 `:9104`（`--calibrate-interval 2 --calibrate-stale 15`）先校准成功 + 灌一条
5 秒前的心跳判 ok，然后 `docker pause yichen-cloud-prometheus-1`，等它改判 alarm。
`docker pause` 用 `try/finally` 包住：一次异常留下一台被冻住的 Prometheus，
后面 CI 每一步都会跟着崩。

| 命令 | 期望 |
| --- | --- |
| `--yes` | **11/11**，D3 打"校准 15 秒没更新（上限 15）……TimeoutError: timed out（校准年龄 16 秒）" |
| `--yes --blind-calibrate` | **10/11，只 D3 红**："pause 前 ok=True、pause 后 alarm=False，note：心跳里的评估时刻落后 47.3 秒；钟差 +0.000 秒（未校准：--blind-calibrate）" |

反证那句 note 就是这一轮的病：尺子被冻住，它还在判 ok，而且自己写着"未校准"。

复跑：`docker pause/unpause` 只碰 Prometheus 容器；跑完照旧
`kill -9 $(cat /tmp/yichen-guard-liveness.pid)` 再跑第 45 步 watchdog。

## 判据在减两台机器的钟，先把钟差量出来

`watchdog.py` 的 C2 / E1 判的是 `receivedAt`（本机 sink）− 注解时刻（Prometheus），
这个减法自带"两机同步"这个没写出来的前提。所以脚本开跑先量钟差：

```
GET /api/v1/query?query=time()   →  scalar，值在 result[1]
skew = prom_time - (t0 + t1) / 2
```

本机实测往返中点后差 `+0.007 / +0.000 / +0.001` 秒（往返 2~16ms）。

| 情形 | 判据 |
| --- | --- |
| `\|skew\| <= 5` | 判 `lag - skew`，上下界 `[-5, 40]` 都要满足 |
| `\|skew\| > 5` | **C2 直接拒判**——秒级阈值在这么大的钟差面前没有意义 |

C2 的 detail 会打出"两机时钟差 +0.005 秒（往返 16ms，判据已按它校准）"，读日志的人
一眼知道这个 40 秒是在什么前提下判的。

### 反证

| 命令 | 期望 |
| --- | --- |
| `--inject-skew 60` | **11/12，只 C2 红**："两机时钟差 +60.0 秒（超过容差 5，往返 16ms）——秒级判据全部不可信" |
| `--inject-skew 3` | **12/12**，C2 打"等到了一条 ≤40 秒的 [39.7, 4.7]"——真实 42.7 秒被 3 秒钟差校准成 39.7 |

`--inject-skew` 只改判据用的 `SKEW`，不改 `SKEW_REAL`：D2 的 stale 用后者。
第一版没拆，反证 A 把真实的 177.9 秒算成 63.5，D2 跟着假红（10/12）。

## 心跳的时刻是减法，负数就没人喊

`watchdog-guard.py` 的 `gap = 现在 - 评估时刻` 两头来自两台机器。上界 `gap > --max-gap` 对负数
永远不成立：把评估时刻写成未来 60 秒，guard 判 **ok**、`gap=-57.9`，并把断链推成
`resolved｜心跳恢复：心跳里的评估时刻落后 -59.9 秒`（142 实测原话）。

判据：`gap < -(--clock-slack)`（默认 5 秒）→ alarm，note 写"评估时刻在未来 X 秒（容差 5）——
两机时钟不同步，判据已失效"。5 秒容纳同机毫秒级抖动，远小于任何一次真实断链。

`yichen_watchdog_gap_seconds` 的哨兵从 `-1` 改成 `NaN`：`-1` 与"评估时刻在未来 1 秒"算出的值
完全重叠，分不开"还没收到过"和"两机差一秒"。

### D2（第 10 项）与反证

| 做法 | 期望 |
| --- | --- |
| `--yes`（主路） | **10/10**；D2 打"判 alarm；note：评估时刻在未来 58.8 秒……灌回正常心跳后回 ok" |
| `--yes --blind-clock` | **9/10，只 D2 红**："没让它 alarm（state{alarm}=1 有=False），note：落后 -40.8 秒" |

D2 起一个独立 guard 实例（`--clock-port`，默认 :9104）：:9101 那头 AM 的真心跳每拍都把评估时刻
换回本机时间，会顶掉灌进去的未来时刻——用 9101 判这一项必然偶发。
## 红了之后，先让那一步把话说完

`integration-ops` 是串行的 60 多步，任何一步红了，后面全部 skipped；而 job 日志要认证，
匿名只能看 annotation。150 连着红两次（第 29 步群机器人适配器、第 58 步停服务到群里看到要多久），
两次都是"知道红了，不知道红了什么"。所以判据之外还有一条工程判据：**失败的那一步必须自己带着现场**。

| 位置 | 判据 |
| --- | --- |
| `verify-alert-forward.py` | A0 端口预检 7 个端口，被占就打出占用者 pid 与命令行；适配器输出落 `/tmp/verify-forward-<port>.log`，A 失败读尾部 |
| `verify-alert-latency-budget.py` | 起接收端前 `port_free(:9099)`，被占就红并注明"上一环没清场，不是本项的问题"；A0 起不来打日志尾部 |
| `build.yml`（B job 末尾） | `if: failure()` 的「红了就把最后写的那份日志贴出来」：把 `/tmp/logs` 下最后写过的日志尾部 40 行贴成 annotation，**不依赖手工维护的清单** |

第 53 步那张 annotation 清单仍是第一道：它列的是"哪几步最需要现场"。新加一刀是因为清单会漏——
第 58 步的日志就不在清单里。

验收这个机制本身的方式：故意让某一步红（占住端口 / `--blind-*` 反证），
读 annotation 应能直接看到该步的 `[FAIL]` 那一行与占用者，而不是只有 `alertmanager.log`。

## 心跳新鲜度：判"等到一条新的"，不判"手上每条都新"

`C2 心跳新鲜` 的判据是 **在 `--fresh-wait`（默认 120 秒）内等到过一条 lag ≤ 40 秒的心跳**。

不能判"手上这几条每条都新鲜"：AM 对同一条 firing 会一遍遍重推它缓存的那份内容，手上的三条
常常是同一份缓存——间隔 20 秒、lag 却每条 +20 秒（141 主路实测 `[48.7, 68.7, 88.7]`，
`startsAt` 完全相同）。上游是活的，只是这一批没赶上新评估。

| 手上这批 | 新判据 |
| --- | --- |
| 全是 20 秒前的同一份新缓存 | 绿（立刻等到） |
| 48 / 68 / 88（旧缓存重推） | 绿（等几秒就有新的） |
| 全是 60 秒且不再变 | **红**（窗口内等不到） |

detail 会同时打出"等到的那个值"和"手上全部 lag + 最旧那条"，并注明"是 AM 重推的缓存，不算故障"。

历史上这里是 `all(lag <= 90)`：注释写 40、代码判 90（**注释不判，代码判**），而实测已经出现
88.7 秒——离上限 1.3 秒。`FRESH_MAX = 90` 现在只给 D2 的 `floor` 用，不再是 C2 的判据。

### 反证

| 命令 | 期望 |
| --- | --- |
| `--inject-cadence 20 --inject-stale 60 --fresh-wait 8` | **11/12，只 C2 红**："8 秒内没等到 ≤40 秒的心跳，手上全部落后 [59.2, 59.2, 59.2]" |
| 不加开关 | **12/12**，C2 打"等到了一条 ≤40 秒的 [31.7]；全部 [31.7, 51.7, 71.7] 秒" |

`--inject-stale N` 让注入的心跳"到达时刻正常、注解时刻早 N 秒"，配短窗口才能模拟"上游不再评估"。
注意窗口内若恰好来了一条真实新鲜心跳，C2 会绿——偶发可接受，别为此把判据做死。

## AM 里在不在，先问这是谁的

问 AM"某条告警在不在"的判据，只能数**不带 `probe` 标签**的记录：

| 脚本 | 判据 | 数上探针的后果 |
| --- | --- | --- |
| `verify-alert-deadman.py` B3 | AM 里查不到 `YichenAlertPipelineDead` | 假红（看起来走了 AM） |
| `verify-alert-watchdog.py` D3 | 暂停期间 AM 里没有 `YichenPrometheusSelfDown` | 假红 |
| `verify-alert-guard-liveness.py` B3 | AM 里查得到 `YichenWatchdogGuardDown` | **假绿**（别人的探针替它撑过） |

做法：每个脚本两个纯函数，`owned()` 只留不带 `probe` 的、`probes()` 数带标的；判据用
`owned()`，detail 里必须打"另有 N 条探针被排除"——**沉默的过滤等于没有过滤**。

**约定**：任何脚本往 AM 灌的探针，labels 必须带 `probe="<脚本名>"`。已有三个脚本这么干
（grouping、grouping-resolved、delivery-retry），139 的 `probe="route-c0"`、140 起 escalation
的 `probe="escalation"` 也照此办理。

### 反证怎么打

| 开关 | 做法 | 期望 |
| --- | --- | --- |
| `--inject-presence` | 往 AM 灌一条**带** `probe` 标的同名告警 | 判据**仍绿**，detail 显示排除 1 条 |
| `--inject-presence --blind-probe`（deadman）/ `--blind-presence`（watchdog） | 灌一条**不带** probe 标的同名告警 | 判据**必须红**——这是约定之前的老行为 |

两个开关成对用：只测前者，可能是"判据根本没走到 AM"；只测后者，可能是"排除逻辑压根没写"。
guard-liveness 的存在性判据只测前者（它本来就是绿，灌带标探针是为了让"排除 1 条"出现在 detail 里）。

## 心跳的节拍（间隔判据）

`C1 心跳节拍`（138 时叫"心跳到达"）关心两件事：**收到几条**、**每条之间隔多久**。

| 项 | 判据 | 反例 |
| --- | --- | --- |
| 条数 | ≥ 3 | 2 条只有一个间隔，"节拍"无从谈起 |
| 每个间隔 | 8 ≤ gap ≤ 60 秒 | 2 秒连发（同一次 flush）/ 90 秒补发（断过） |

**不要判"注解时刻有没有变"**：AM 对同一条 firing 做 repeat 时推的是缓存，`annotations`
与 `startsAt` 都不会刷新。本轮主路实测三条 `receivedAt` 相隔 15/20 秒，评估时刻却是同一个
`1.798183848336e+09`。判它会 100% 假红。时刻的事由 C2（落后 ≤90s）、D2（暂停期间变旧）、
E1（恢复后重新走）负责。

### 反证：开关必须在脚本里

往落盘文件从外面追加记录**不管用**：C0 判完会擦两遍（第二遍迟 6 秒），外部写入大概率落在
擦除窗口里——`grep -c` 当时数得到 3 条，最终文件里 0 条，脚本照常 12/12 绿。

所以反证用 `--inject-cadence N`：C0 擦完之后、C 段之前，往落盘写 3 条相隔 N 秒的假心跳，
时刻从 `SINCE` 起算。验证"PASS 不是因为判据松"：

| 命令 | 期望 |
| --- | --- |
| `--inject-cadence 1` | **11/12，只 C1 红**（`间隔 [1.0, 1.0]`） |
| `--inject-cadence 90` | **11/12，只 C1 红**（`间隔 [90.0, 90.0]`） |
| 不加开关 | **12/12**，C1 打 `3 条，间隔 [20.0, 20.0] 秒` |

边界不用起服务，直接喂 `cadence()`：`8` 和 `60` 绿，`7.9` 和 `61` 红，`(20, 2)` 红，2 条红。

注入器自己也会骗人：描述里的时刻用 `{:.6e}` 会丢精度（`1.798185e+09` 与真实值差 430 秒），
C2 跟着红。用 `repr()`。

### C0 探针必须自绝于心跳

路由探针（`probe_route()` 灌的那条"不带 instance"）过了 `endsAt` 还会被 AM 按
`repeat_interval` 重推，实测多推了 90 秒。它没有数字，混进 C/D 段就会把 D2 判成
"心跳的注解里没有可解析的评估时刻"。两条规矩：

1. 探针 labels 必须带 `probe="route-c0"`，`heartbeats()` 见到 `probe` 标签直接跳过；
2. 判完立刻往 AM 送一条 `endsAt` 在过去的同 labels 告警，让它转 resolved。

**任何往 `:9101` 落盘写实验性告警的脚本，都要带 `probe` 标签。**

## 心跳是谁的（认领判据）

`verify-alert-watchdog.py` 从 `:9101` 的落盘里读心跳。判据是 **`alertname` + 没有 `instance`**，
不是只看 `alertname`：

| 记录 | labels | 认不认 |
| --- | --- | --- |
| Prometheus 真规则（`timestamp(vector(1))`） | 无 instance | 认 |
| deadman / guard-liveness 灌的假心跳 | 无 instance | 认（冒充心跳是它们的本分） |
| 135 的升级探针（真名 + `escalation-probe-f1-…:9999`） | 有 instance | **不认** |

为什么不是"instance 等于某个值"：真心跳的 expr 是 `timestamp(vector(1))`，`vector(1)` 不带
标签，**它根本没有 instance**。第一版设计就写错在这里，跑起来 B2 立刻红（`实际 instance：['-']`）。

两层都生效才算过：

1. **路由层**：`alertmanager.yml` 的心跳路由是
   `matchers: ['alertname="YichenWatchdog"', 'instance=""']`。验证办法——起一个 sink 在 9101，
   往 AM POST 两条同名告警（一条带 instance、一条不带），**带 instance 的那条必须 0 条到达**。
2. **脚本层**：`heartbeats()` 的 `no_instance=True`，并且只认 `since`（落盘清空时刻）之后的记录。

这两层都不用人工记着——脚本自己有一项 `C0 路由只放真心跳`：起好 sink 之后往 AM 同时塞
一条带 instance、一条不带，前者必须 0 条到达、后者 ≥1 条。探针的 `endsAt` 要卡在"够 AM
推一次、又不活到 C 段"之间（实测 15 秒），推完还要把落盘擦两遍（中间等 6 秒），否则迟到的
推送会留一条没有数字的假心跳，把紧接着的 C2 判成"拿不到注解时刻"。

### 反证怎么打

| 反证 | 做法 | 期望 |
| --- | --- | --- |
| A 别人的记录不算 | 脚本跑着时往 `--beat-out` 追加一条带 `instance=escalation-probe-f1-inject:9999`、描述写"f1 号探针"的心跳 | 仍 **11 / 11**，日志出现"已按 instance 排除" |
| B 判据没放宽 | 追加一条**不带 instance**、注解时刻 `0` 的心跳 | `C2 心跳新鲜` **必须红**（落后 ≈ 17.98 亿秒） |
| C 旧行为会中招 | `--blind-identity` 跑 + 同一条 A | `C2` **必须红** |

B 和 C 缺一不可：只有 A 绿，可能是"判据松到永远绿"；只有 B 红，可能是"根本没认出谁是谁"。

**注入器本身也要检查。** 这一轮 B 第一次是绿的：注入器给"坏时刻"那条也带了
`instance: localhost:9090`，被新判据挡掉了——反证被自己的判据挡掉，看起来像"判据太松"。
先 `cat` 一眼注入进去的 labels，再判脚本。

## 验证脚本不许替人杀进程

9 个告警验证脚本要在宿主机固定端口上起假接收端/假机器人/适配器。这些端口在本机可能
**真被占着**（用户开着的 `alert-sink` / `alert-forward` / `alert-escalate`）。以前的
`free_port()` 是 `lsof … | xargs kill -9`，一句话打掉，日志里不提。现在分三种语义
（详见 `docs/design/port-guard.md`）：

| 场合 | 函数 | 行为 |
| --- | --- | --- |
| 起进程前 | `require_free(port, label)` | 被占就红，打印端口、标签、`lsof` 查询命令 |
| 收尾清理 | `wait_port_released(port, 6s)` | 只等释放；超时打 `[INFO]`，不杀也不红 |
| 自己上一轮留的 | `clear_own_guard(port)` | 只 kill pid 文件里记的、且确实占着该端口的那个 |

涉及脚本：`verify-chain-coverage.py`、`verify-alert-escalation.py`、
`verify-alert-guard-liveness.py`、`verify-alert-deadman.py`、
`verify-alert-channel-dead.py`、`verify-alert-watchdog.py`、`verify-alert-span.py`。
`verify-alert-storm.py` / `verify-alert-blind.py` 本来就是"占就红"，只统一了函数名与提示语。

### 判据

| 项 | 断言 | 实测 |
| --- | --- | --- |
| 反证 A | 占住 9099 → 跑 136 → `exit=1` 且占位进程仍在 | A1–C1 过后在 `require_free` 红 |
| 反证 B | 占住 9103 → 跑 135 → `exit=1` 且占位进程仍在 | 提示"端口 9103（升级进程）被占用" |
| 反证 C | 占 9101 + pid 文件写假 pid → 红，不杀 | 占位进程仍在 |
| 正路 D | pid 文件正确时清掉自己上一轮留守的 guard | 退出码 `-9`、端口释放 |
| 正路 | 135 九项、136 六项仍全过 | 9/9（1 分 21 秒）、6/6（1 分 52 秒） |

### 怎么看一条反证是不是真的

反证 A 第一次"通过"其实是假过：Prometheus 没起，136 的 `D1` 预检先红，端口守卫根本
没被执行到。所以反证不能只看 `exit != 0`，要看清**红在哪一句**：

```bash
# 反证的正确姿势：先看红的位置，再验进程还活着
python3 -m http.server 9099 &            # 占位（模拟别人的进程）
PID=$(lsof -nP -iTCP:9099 -sTCP:LISTEN -t)
python3 scripts/verify-chain-coverage.py; echo "exit=$?"   # 应在 require_free 处红
tail -4 /dev/null; kill -0 $PID && echo "占位进程还在（对）"
lsof -nP -iTCP:9099 -sTCP:LISTEN -t | xargs -r kill -9     # 自己清场
```

### 认下的边界

- 连续跑多个脚本时，若前一个崩了留孤儿，后一个会红。这是要的行为：红里给的是
  "先看是谁"，而不是替你杀。
- 132（`verify-alert-guard-liveness.py`）**故意**留守 guard，pid 写
  `/tmp/yichen-guard-liveness.pid`。之后再跑 131 会红并指路这个文件——那不是残留，
  是别人还要用的进程。
- `TIME_WAIT` 不算占用：那种状态没有 `LISTEN`，`connect_ex` 拿不到 0。

## 链路上还有哪一跳没人看

`scripts/verify-chain-coverage.py`（6 项，本机 1 分 48 秒 @ 系统 `python3`）。
前三项对静态账（读 `prometheus.yml` / `rules.yml` / `chain-coverage.yml`），
后一项真 kill 一次进程。它自己拉起 `alert-sink.py`（`:9099`）与 `alert-forward.py`
（`:9100`），跑完自己清掉，不动别人的容器。**零第三方依赖**：不 `import yaml`，
装没装 PyYAML 都跑得动（原因见下）。

### 判据

| 项 | 断言 | 说明 |
| --- | --- | --- |
| A1 | `prometheus.yml` 有 5 个 job | 加/删 job 要同步改断言，不许"少一个也无所谓" |
| A2 | 5 条 `up{job="X"} == 0` 覆盖 5 个 job | 逐条打印 alert→job |
| B1 | `alert-forward` 有 up 规则且**不带 `bot`** | 带着就打到已经死掉的 `:9100` |
| B2 | 覆盖 ∪ `exempt` == 全部 job，且理由 ≥20 字 | 白名单不许写空话 |
| C1 | 规则里的 job 都在 `prometheus.yml` 里 | 改名即红 |
| D1 | 真起适配器 → `up=1` → **基线干净** → kill → `up=0` → `startsAt` 晚于 kill 的那条 `YichenAlertForwardDown` 落到 sink | 唯一"它真的会喊"的证据 |

`chain-coverage.yml` 里另有一份 `unscraped`：`alert-sink.py` 与 `alertmanager` 两个
**没有被 Prometheus 抓**的进程，写明为什么这一轮不设规则。它不参与 A/B 断言，
意思是"让人看得见还有谁没有观察者"，不是"已经覆盖了"。

### 反向证明

```bash
# 静态三条，几秒出结果（只对账，不起进程）
python3 scripts/verify-chain-coverage.py --static-only

# 一：把 YichenAlertForwardDown 从 rules.yml 删掉 → A2 覆盖 4 个、B1 红、B2 红（2/5）
# 二：给它加 bot: "true" → B1 红（4/5）
# 三：把 job="alert-forward" 拼成 "alert-foward" → C1 红、B2 红（2/5）
```

行为那条（D1）的红靠真 kill，改文件造不出来——也可以把等待压短：

```bash
# 四：--wait-firing 5 → D1 红（exit=1、CHECKS=6 PASS=5），因为 for 1m 根本没过去
python3 scripts/verify-chain-coverage.py --wait-firing 5
```

### D1 为什么要先清基线

这条告警如果早就在 firing，AM 每 `group_interval` 都会重推一次，"sink 里出现过这个名字"
就成立了——证明的是"它一直在响"，不是"这次 kill 引发的"。踩过一次：改完去依赖本机
**26 秒就绿**，`for: 1m` 根本没过去。现在的两条约束：

- 起适配器后等 `up=1`，再等 AM 里没有这条（`--wait-baseline 180`，给 resolve 留够 1 分钟）。
  AM 读不到返回 `None`，`None != False`，所以读不到也当不干净——宁可红。
- 命中条目的 `startsAt` 必须 ≥ kill 时刻（-5 秒容差），`startsAt` 解析不了记 0。

### 为什么不用 PyYAML

CI 的 `python3` 没有这个包，本机沙箱解释器恰好装了——**"本机能跑"在 CI 上会直接失效**。
第一次推送就是这么假绿的：脚本 3.47 秒崩在 `import yaml`，退出码又被 `… 2>&1 | tee log`
吞掉，步骤 4 秒 success（而 D1 逻辑上不可能 4 秒）。

现在的做法：

- 三处解析改文本解析：`job_name` 行、按缩进扫 `rules.yml`（组 `- name:` / 规则 `- alert:` /
  `expr:` / `labels.bot:`）、`exempt` 与 `unscraped` 段。`expr: |` 块标量单独处理——
  `YichenServiceDown` 是 `label_replace` 套两层，不处理会漏掉一个 job。
- 用 PyYAML 作对照跑一遍，两边结果必须一致（jobs 5、up 规则 5、coverage 0/2）。
- 脚本结尾打 `CHECKS=N PASS=M`；CI 那一步 `grep -qE "^CHECKS=6 PASS=6$"`，不匹配就红。

其余老脚本（`verify-scheduler-alerts.py`、`verify-metric-coverage.py`、
`verify-alert-label-coverage.py`、`verify-alert-watchdog.py`、`verify-alert-rules.sh`）
仍 `import yaml`，CI 的 B job 开头加了一步 `sudo apt-get install python3-yaml` 兜底——
它们之前也是 0~2 秒"通过"的（同样崩在 import），退出码透传后会真跑，真跑才可能真红。

### 步骤写法（不只是这一步）

`build.yml` 里 16 处 `python3 … 2>&1 | tee /tmp/logs/x.log` 全部改成
`… > /tmp/logs/x.log 2>&1; rc=$?; cat /tmp/logs/x.log; exit $rc`。实测同一段一跑就崩的代码：

| 写法 | 结果 |
| --- | --- |
| `… 2>&1 \| tee log` | `exit=0`（崩了也绿） |
| `… > log 2>&1; rc=$?; cat log; exit $rc` | `exit=7`（崩了就红） |

### 两个坑

- **改完 `rules.yml` 不重载 Prometheus，D1 会干等 240 秒才红**。本机没开
  `--web.enable-lifecycle`，要 `docker exec yichen-cloud-prometheus-1 kill -HUP 1`。
  脚本已加预检：`/api/v1/rules` 里没有这条规则时几秒内红并直接提示 HUP。
- **刚重启的 Prometheus 里 `up` 是 `unknown` 不是 `0`**，那 15 秒规则没有样本。

复跑：需要 9090/9093 可达、9099 与 9100 空闲。端口被占时脚本**直接红并打出占用者**，
不会替你杀（137 改的，见「验证脚本不许替人杀进程」）。`python3` 装没装 PyYAML 都可以；
本机 `docker compose up -d prometheus alertmanager` 后再跑，否则 D1 的预检会几秒红
（提示"Prometheus 里没有 YichenAlertForwardDown"）。
