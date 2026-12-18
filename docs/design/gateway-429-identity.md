# 网关 429 没有身份：告警问"是攻击还是规则过紧"，可它没告诉你是谁

## 现象

Prometheus 里 429 的序列长这样：

```
http_server_requests_seconds_count{application="yichen-gateway", status="429",
  error="ParamFlowException", uri="UNKNOWN", job="yichen-services"}
```

`status` 有、`uri` 是 `UNKNOWN`。于是 `YichenRateLimited` 的告警描述写着"确认是攻击还是规则过紧
（GatewayRateLimitConfiguration）"——值班的人打开这条告警，看到的是"网关有 429"，却不知道是
`yichen-auth`（10 QPS，可能被撞库）还是 `yichen-payment-service`（30 QPS，可能规则太紧）。
这两件事的处理方式完全相反：一个要封 IP，一个要调阈值。

## 为什么 uri 是 UNKNOWN

429 不是业务 Controller 返回的，是 Sentinel 的 SCG fallback 直接写回响应：

- `GatewayRateLimitConfiguration` 只负责 `GatewayRuleManager.loadRules(...)`；
- 规则命中后抛 `BlockException`（按路由配的规则在 `RESOURCE_MODE_ROUTE_ID` 下是
  `ParamFlowException`），由 `SentinelGatewayBlockExceptionHandler` 交给
  `GatewayCallbackManager.getBlockHandler()` 写响应；
- 这条链路没有走 `RoutePredicateHandlerMapping` 的路径模板解析，所以 Boot 的 HTTP 观测
  拿不到 `@RequestMapping`/路由 pattern，只能标 `UNKNOWN`。

也就是说：**限流发生在"路由模板落地之前"，指标自然没有路由身份。** 这不是指标丢了，是生成
指标的那一刻确实不知道。

## 方案：在 fallback handler 里自报家门

`com.alibaba.csp.sentinel.adapter.gateway.sc.callback.BlockRequestHandler` 是
`@FunctionalInterface`（`Mono<ServerResponse> handleRequest(ServerWebExchange, Throwable)`），
SCA 的 `SentinelSCGAutoConfiguration` 用 `ObjectProvider<BlockRequestHandler>.getIfAvailable(...)`
取它，取不到才用内置 lambda。所以**容器里放一个自己的 bean 就能接管**，不改 Sentinel 代码。

接管后做两件事：

1. 记一条 `yichen_gateway_rate_limited_total{route="yichen-auth"}`。`route` 取自
   `ParamFlowException.getResourceName()`（路由模式下 resource 就是 routeId）；取不到时回落
   `generic` 的 `BlockException.getRule().getResource()`；再取不到标 `"unknown"`。
   **不静默丢样本**：宁可看到 `route="unknown"` 去查，也不要少一条。
2. 响应照旧：状态码、响应体、content-type 全部读 `FallbackProperties`
   （`spring.cloud.sentinel.scg.fallback.*`），所以 429 的 body 与改前逐字节一致，
   `verify-ratelimit.py` 对 `{"code":429,"message":"触发网关限流，请稍后重试","data":null}`
   的断言不用动——它是这次改动的回归护栏。

## 告警改按 route 分组

```yaml
- alert: YichenRateLimited
  expr: sum by (route) (rate(yichen_gateway_rate_limited_total{job="yichen-services"}[5m])) > 0.5
```

`summary` 带 `{{ $labels.route }}`。原来的 `http_server_requests_seconds_count{status="429"}`
表达式被替换而不是并存：两者描述的是同一批请求，并存就会一条原因出两条告警（第八十六轮踩过的
重复投递）。

代价：这条告警从此依赖自定义 counter 存在。如果 bean 没注册上，counter 不会出现，告警会静默失明
——所以 `verify-ratelimit.py` 必须断言"打出一批 429 之后，counter 里必须出现带 route 标签的样本"，
这是本轮的真正护栏，也是负向验证的靶子。

## 验收

1. `verify-ratelimit.py` 新增断言：`yichen_gateway_rate_limited_total` 在 auth/order 两条路由上
   都有 >0 的样本，且 `route` 不是 `unknown`。
2. 负向：把 handler 换回默认（去掉 bean）→ 断言红，且报错明确指出"counter 不存在"。
3. promtool：`rules_test.yml` 的 429 正例/反例改为带 `route` 标签的新表达式。

## 动手时踩到的四个坑

1. **只声明 bean 不够，`initFallback()` 会再覆盖一次。**
   `SentinelSCGAutoConfiguration.init()` 的顺序是：先 `blockRequestHandlerOptional.ifPresent(...)`
   收编我们的 bean，紧接着 `initFallback()` 发现 `spring.cloud.sentinel.scg.fallback.mode=response`
   且 `response-body` 非空，于是**又一次** `GatewayCallbackManager.setBlockHandler(内置 lambda)`。
   本项目正好这么配，所以"声明一个 bean"会被静默盖掉：限流照常、429 照常，身份没了。
   解法是 `SmartInitializingSingleton`——它的时机晚于自动配置的 `@PostConstruct`，顺序确定。

2. **`FlowException.getRule()` 在 rule 为空时会自己 NPE。**
   文档上 `getRule()` 返回值可空，实际 1.8.9 里它走 `rule.as(FlowRule.class)`，rule 为 null 直接
   炸。写 `if (x.getRule() != null)` 挡不住——调用那一刻就抛了。只能 try 起来兜住。
   这是单测抓出来的，不是读代码看出来的。

3. **`MockServerWebExchange` 里只 subscribe 不 `writeTo`，拿不到状态码。**
   Sentinel 自己是 `response.writeTo(exchange, context)` 才把 429 落盘的；测试里必须同样走
   `writeTo`（给一个带 `ServerCodecConfigurer` 的 `ServerResponse.Context`），否则
   `getStatusCode()` 是 null，误以为"没写状态码"。

4. **`verify-ratelimit.py` 的 order 压测本来就卡在阈值边界上。**
   100 并发在本机要跑 1.4~2.2 秒，50 QPS 的阈值意味着"跨 1 秒拦 50 个、跨 2 秒基本全放行"。
   网关刚重启时连跑两次都是 `{200: 100}`，报"限流没生效"，其实只是没热。改成热身一轮 +
   200 并发（即使摊到 3 秒，每秒也有 66 个过阈值），冷启动复测稳定。

## 一个仍在的取舍

告警从"任何 429"收窄成"网关 fallback 写回的 429"。目前网关是唯一的 429 产生者，覆盖面不变；
但如果将来某个业务服务自己返回 429，这条规则看不到。接入时应该同时补一条按服务名分组的规则，
而不是把这条改回去——改回去就重新失去身份。
