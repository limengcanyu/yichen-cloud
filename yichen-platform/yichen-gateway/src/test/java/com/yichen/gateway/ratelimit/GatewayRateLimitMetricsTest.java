package com.yichen.gateway.ratelimit;

import static org.assertj.core.api.Assertions.assertThat;

import com.alibaba.cloud.sentinel.gateway.FallbackProperties;
import com.alibaba.csp.sentinel.slots.block.flow.FlowException;
import com.alibaba.csp.sentinel.slots.block.flow.FlowRule;
import com.alibaba.csp.sentinel.slots.block.flow.param.ParamFlowException;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import org.junit.jupiter.api.Test;
import org.springframework.http.MediaType;
import org.springframework.http.codec.ServerCodecConfigurer;
import org.springframework.mock.http.server.reactive.MockServerHttpRequest;
import org.springframework.mock.web.server.MockServerWebExchange;
import org.springframework.web.reactive.function.server.ServerResponse;

/** 见 docs/design/gateway-429-identity.md：429 必须带得上"被限的是哪条路由" */
class GatewayRateLimitMetricsTest {

    /**
     * Sentinel 自己是 {@code response.writeTo(exchange, context)} 把 429 写出去的；
     * 只 subscribe 那个 Mono 不会真正落盘，所以测试也得走 writeTo。
     */
    private static final ServerResponse.Context CONTEXT = new ServerResponse.Context() {
        @Override
        public java.util.List<org.springframework.http.codec.HttpMessageWriter<?>> messageWriters() {
            return ServerCodecConfigurer.create().getWriters();
        }

        @Override
        public java.util.List<org.springframework.web.reactive.result.view.ViewResolver> viewResolvers() {
            return java.util.List.of();
        }
    };

    private final SimpleMeterRegistry registry = new SimpleMeterRegistry();

    private final GatewayRateLimitMetrics metrics = new GatewayRateLimitMetrics(registry);

    @Test
    void should_tag_route_from_param_flow_exception() {
        metrics.record(new ParamFlowException("yichen-auth", ""));

        assertThat(registry.get(GatewayRateLimitMetrics.METRIC_NAME)
                        .tag("route", "yichen-auth")
                        .counter()
                        .count())
                .isEqualTo(1.0);
    }

    @Test
    void should_accumulate_on_the_same_route() {
        metrics.record(new ParamFlowException("yichen-payment-service", ""));
        metrics.record(new ParamFlowException("yichen-payment-service", ""));

        assertThat(registry.get(GatewayRateLimitMetrics.METRIC_NAME)
                        .tag("route", "yichen-payment-service")
                        .counter()
                        .count())
                .isEqualTo(2.0);
        assertThat(registry.find(GatewayRateLimitMetrics.METRIC_NAME)
                        .tag("route", "yichen-auth")
                        .counter())
                .as("没被限过的路由不该凭空多出一条序列")
                .isNull();
    }

    @Test
    void should_fall_back_to_rule_resource() {
        FlowRule rule = new FlowRule("yichen-order-service");
        assertThat(GatewayRateLimitMetrics.routeOf(new FlowException("default", rule)))
                .isEqualTo("yichen-order-service");
    }

    @Test
    void should_mark_unknown_instead_of_throwing() {
        assertThat(GatewayRateLimitMetrics.routeOf(new IllegalStateException("boom")))
                .isEqualTo("unknown");
        // FlowException 的 rule 为空时，getRule() 自己会 NPE，这里必须被兜住
        assertThat(GatewayRateLimitMetrics.routeOf(new FlowException("default", (FlowRule) null)))
                .isEqualTo("unknown");
        assertThat(GatewayRateLimitMetrics.routeOf(new ParamFlowException(" ", "")))
                .isEqualTo("unknown");
    }

    @Test
    void should_render_429_body_unchanged_and_count_it() {
        FallbackProperties fallback = new FallbackProperties()
                .setMode("response")
                .setResponseStatus(429)
                .setResponseBody("{\"code\":429,\"message\":\"触发网关限流，请稍后重试\",\"data\":null}");
        CountingBlockRequestHandler handler = new CountingBlockRequestHandler(metrics, fallback);
        MockServerWebExchange exchange = MockServerWebExchange.from(
                MockServerHttpRequest.get("/api/auth/login").build());

        handler.handleRequest(exchange, new ParamFlowException("yichen-auth", ""))
                .flatMap(response -> response.writeTo(exchange, CONTEXT))
                .block();

        assertThat(exchange.getResponse().getStatusCode().value()).isEqualTo(429);
        assertThat(exchange.getResponse().getHeaders().getContentType()).isEqualTo(MediaType.APPLICATION_JSON);
        assertThat(exchange.getResponse().getBodyAsString().block())
                .isEqualTo("{\"code\":429,\"message\":\"触发网关限流，请稍后重试\",\"data\":null}");
        assertThat(registry.get(GatewayRateLimitMetrics.METRIC_NAME)
                        .tag("route", "yichen-auth")
                        .counter()
                        .count())
                .isEqualTo(1.0);
    }

    @Test
    void should_still_return_429_when_metric_registry_breaks() {
        GatewayRateLimitMetrics broken = new GatewayRateLimitMetrics(new SimpleMeterRegistry()) {
            @Override
            public void record(Throwable throwable) {
                throw new IllegalStateException("registry down");
            }
        };
        CountingBlockRequestHandler handler =
                new CountingBlockRequestHandler(broken, new FallbackProperties().setMode("response"));
        MockServerWebExchange exchange = MockServerWebExchange.from(
                MockServerHttpRequest.get("/api/orders").build());

        handler.handleRequest(exchange, new ParamFlowException("yichen-order-service", ""))
                .flatMap(response -> response.writeTo(exchange, CONTEXT))
                .block();

        assertThat(exchange.getResponse().getStatusCode().value())
                .as("限流本身比监控重要：记指标失败也要回 429，不能变 500")
                .isEqualTo(429);
    }

    @Test
    void should_use_default_body_when_fallback_body_missing() {
        CountingBlockRequestHandler handler =
                new CountingBlockRequestHandler(metrics, new FallbackProperties().setMode("response"));
        MockServerWebExchange exchange = MockServerWebExchange.from(
                MockServerHttpRequest.get("/api/orders").build());

        handler.handleRequest(exchange, new ParamFlowException("yichen-order-service", ""))
                .flatMap(response -> response.writeTo(exchange, CONTEXT))
                .block();

        assertThat(exchange.getResponse().getBodyAsString().block())
                .contains("\"code\":429")
                .contains("触发网关限流");
    }
}
