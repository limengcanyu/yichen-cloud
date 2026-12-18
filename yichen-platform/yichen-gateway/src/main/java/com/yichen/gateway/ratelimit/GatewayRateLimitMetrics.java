package com.yichen.gateway.ratelimit;

import com.alibaba.csp.sentinel.slots.block.AbstractRule;
import com.alibaba.csp.sentinel.slots.block.BlockException;
import com.alibaba.csp.sentinel.slots.block.flow.param.ParamFlowException;
import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.MeterRegistry;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Component;

/**
 * 网关限流的"身份"指标。
 *
 * <p>Boot 自己那条 {@code http_server_requests_seconds_count{status="429"}} 的 {@code uri} 是
 * {@code UNKNOWN}：429 由 Sentinel 的 SCG fallback 在路由模板落地之前写回，观测拿不到路径模板。
 * 结果是告警只能说"网关在被限流"，说不出是哪条路由——而"撞库"和"阈值太紧"的处理方式相反。
 *
 * <p>这条 counter 在 fallback handler 里自报家门：{@code route} 取规则的 resource（网关规则按
 * routeId 配，见 {@code GatewayRateLimitConfiguration}），所以它天然带身份。
 */
@Component
public class GatewayRateLimitMetrics {

    private static final Logger log = LoggerFactory.getLogger(GatewayRateLimitMetrics.class);

    /** 指标名：只为被拒的请求计数，不含放行的 */
    public static final String METRIC_NAME = "yichen_gateway_rate_limited_total";

    /** 拿不到规则时的兜底标签：宁可难看，也不要静默少一条 */
    static final String UNKNOWN_ROUTE = "unknown";

    private final MeterRegistry registry;

    public GatewayRateLimitMetrics(MeterRegistry registry) {
        this.registry = registry;
    }

    /** 记一次拒绝。每次现取 counter：route 的取值只有个位数，注册表本身会复用实例 */
    public void record(Throwable throwable) {
        Counter.builder(METRIC_NAME)
                .description("网关按路由限流拒绝的请求数（429 的真实身份）")
                .tag("route", routeOf(throwable))
                .register(registry)
                .increment();
    }

    /**
     * 从异常反推被限的路由。
     *
     * <p>路由模式（{@code RESOURCE_MODE_ROUTE_ID}）下 Sentinel 抛的是 {@link ParamFlowException}，
     * 它的 {@code resourceName} 就是 routeId；普通 {@link BlockException} 则回落到规则上的 resource。
     * 两条都取不到才标 unknown——不抛异常，限流响应不能因为记指标失败而变成 500。
     *
     * <p>{@code BlockException.getRule()} 必须包在 try 里：Sentinel 1.8.9 的
     * {@code FlowException.getRule()} 在 rule 为空时会自己 NPE（`rule.as(...)`），
     * 一个 getter 会抛，拿它的返回值判空是挡不住的。
     */
    static String routeOf(Throwable throwable) {
        if (throwable instanceof ParamFlowException paramFlow) {
            String resource = paramFlow.getResourceName();
            if (resource != null && !resource.isBlank()) {
                return resource;
            }
        }
        if (throwable instanceof BlockException block) {
            try {
                AbstractRule rule = block.getRule();
                if (rule != null
                        && rule.getResource() != null
                        && !rule.getResource().isBlank()) {
                    return rule.getResource();
                }
            } catch (RuntimeException e) {
                log.debug("无法从限流异常取规则：{}", e.toString());
            }
        }
        return UNKNOWN_ROUTE;
    }
}
