package com.yichen.gateway.config;

import com.alibaba.cloud.sentinel.gateway.FallbackProperties;
import com.alibaba.cloud.sentinel.gateway.scg.SentinelGatewayProperties;
import com.alibaba.csp.sentinel.adapter.gateway.common.SentinelGatewayConstants;
import com.alibaba.csp.sentinel.adapter.gateway.common.api.GatewayApiDefinitionManager;
import com.alibaba.csp.sentinel.adapter.gateway.common.rule.GatewayFlowRule;
import com.alibaba.csp.sentinel.adapter.gateway.common.rule.GatewayRuleManager;
import com.alibaba.csp.sentinel.adapter.gateway.sc.callback.BlockRequestHandler;
import com.alibaba.csp.sentinel.adapter.gateway.sc.callback.GatewayCallbackManager;
import com.yichen.gateway.ratelimit.CountingBlockRequestHandler;
import com.yichen.gateway.ratelimit.GatewayRateLimitMetrics;
import jakarta.annotation.PostConstruct;
import java.util.List;
import java.util.Set;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.SmartInitializingSingleton;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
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

    /**
     * 接管 429 的兜底响应，好让"被限的是哪条路由"有地方记。
     *
     * <p>为什么不能只声明这个 bean：{@code SentinelSCGAutoConfiguration} 的 {@code init()} 先按
     * {@code ObjectProvider<BlockRequestHandler>} 收编我们，紧接着 {@code initFallback()} 在
     * {@code spring.cloud.sentinel.scg.fallback.mode=response} 时**再覆盖一次**（本项目正是这么配的），
     * 于是 bean 声明本身会被静默盖掉。所以还要在 {@link #rateLimitIdentityRegistrar} 里最后接管一次。
     */
    @Bean
    public BlockRequestHandler countingBlockRequestHandler(
            GatewayRateLimitMetrics metrics, SentinelGatewayProperties properties) {
        FallbackProperties fallback = properties.getFallback();
        return new CountingBlockRequestHandler(metrics, fallback == null ? new FallbackProperties() : fallback);
    }

    /**
     * 在所有单例初始化完之后再接管一次限流兜底处理器。
     *
     * <p>{@link SmartInitializingSingleton} 的时机晚于自动配置的 {@code @PostConstruct}，顺序是确定的，
     * 不依赖 bean 定义的先后。{@code yichen.gateway.rate-limit.identity-enabled=false} 可退回内置
     * 处理器（此时 429 又会丢掉路由身份），用来做负向验证。
     */
    @Bean
    public SmartInitializingSingleton rateLimitIdentityRegistrar(
            BlockRequestHandler countingBlockRequestHandler,
            @Value("${yichen.gateway.rate-limit.identity-enabled:true}") boolean identityEnabled) {
        return () -> {
            if (!identityEnabled) {
                log.warn("限流身份已被显式关闭（yichen.gateway.rate-limit.identity-enabled=false），429 将不带 route 标签");
                return;
            }
            GatewayCallbackManager.setBlockHandler(countingBlockRequestHandler);
            log.info("限流兜底处理器已接管：429 会带 route 身份（指标 yichen_gateway_rate_limited_total）");
        };
    }

    private GatewayFlowRule routeRule(String routeId, int qps) {
        return new GatewayFlowRule(routeId)
                .setResourceMode(SentinelGatewayConstants.RESOURCE_MODE_ROUTE_ID)
                .setCount(qps)
                .setIntervalSec(1);
    }
}
