package com.yichen.gateway.config;

import com.alibaba.csp.sentinel.adapter.gateway.common.SentinelGatewayConstants;
import com.alibaba.csp.sentinel.adapter.gateway.common.api.GatewayApiDefinitionManager;
import com.alibaba.csp.sentinel.adapter.gateway.common.rule.GatewayFlowRule;
import com.alibaba.csp.sentinel.adapter.gateway.common.rule.GatewayRuleManager;
import jakarta.annotation.PostConstruct;
import java.util.List;
import java.util.Set;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.context.annotation.Configuration;

/**
 * 网关限流规则（本地兜底版）。
 *
 * <p>规则先写死在代码里，保证开箱就有限流；生产环境把规则源换成 Nacos 数据源
 * （{@code spring.cloud.sentinel.datasource.*}）后，这几条会被动态规则覆盖。
 * 触发限流时由 {@code spring.cloud.sentinel.scg.fallback} 返回 429 + 统一错误体。
 */
@Configuration
public class GatewayRateLimitConfiguration {

    private static final Logger log = LoggerFactory.getLogger(GatewayRateLimitConfiguration.class);

    @PostConstruct
    public void initGatewayRules() {
        List<GatewayFlowRule> rules = List.of(
                // 登录/刷新是暴力破解的主要入口，按路由限流，单实例 10 QPS
                routeRule("yichen-auth", 10),
                routeRule("yichen-order-service", 50),
                routeRule("yichen-payment-service", 30));
        GatewayRuleManager.loadRules(Set.copyOf(rules));
        log.info(
                "网关限流规则已加载 rules={} apis={}",
                rules.size(),
                GatewayApiDefinitionManager.getApiDefinitions().size());
    }

    private GatewayFlowRule routeRule(String routeId, int qps) {
        return new GatewayFlowRule(routeId)
                .setResourceMode(SentinelGatewayConstants.RESOURCE_MODE_ROUTE_ID)
                .setCount(qps)
                .setIntervalSec(1);
    }
}
