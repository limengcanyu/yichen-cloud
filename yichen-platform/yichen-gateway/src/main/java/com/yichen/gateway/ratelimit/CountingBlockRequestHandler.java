package com.yichen.gateway.ratelimit;

import com.alibaba.cloud.sentinel.gateway.FallbackProperties;
import com.alibaba.csp.sentinel.adapter.gateway.sc.callback.BlockRequestHandler;
import java.net.URI;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.http.MediaType;
import org.springframework.web.reactive.function.server.ServerResponse;
import org.springframework.web.server.ServerWebExchange;
import reactor.core.publisher.Mono;

/**
 * 接管 Sentinel 的限流兜底响应，顺便把"被限的是谁"记下来。
 *
 * <p>SCA 的 {@code SentinelSCGAutoConfiguration} 用
 * {@code ObjectProvider<BlockRequestHandler>.getIfAvailable(...)} 取兜底处理器，容器里有这个 bean
 * 就用它，所以接管是官方留的口子，不需要改 Sentinel。
 *
 * <p>响应本身完全照 {@link FallbackProperties}（{@code spring.cloud.sentinel.scg.fallback.*}）渲染，
 * 状态码与 body 与内置版本一致——{@code verify-ratelimit.py} 对 429 body 的断言就是这次改动的护栏。
 */
public class CountingBlockRequestHandler implements BlockRequestHandler {

    private static final Logger log = LoggerFactory.getLogger(CountingBlockRequestHandler.class);

    private static final String DEFAULT_BODY = "{\"code\":429,\"message\":\"触发网关限流，请稍后重试\",\"data\":null}";

    private static final MediaType DEFAULT_CONTENT_TYPE = MediaType.APPLICATION_JSON;

    private final GatewayRateLimitMetrics metrics;

    private final FallbackProperties fallback;

    public CountingBlockRequestHandler(GatewayRateLimitMetrics metrics, FallbackProperties fallback) {
        this.metrics = metrics;
        this.fallback = fallback;
    }

    @Override
    public Mono<ServerResponse> handleRequest(ServerWebExchange exchange, Throwable throwable) {
        String route = GatewayRateLimitMetrics.routeOf(throwable);
        try {
            metrics.record(throwable);
        } catch (RuntimeException e) {
            // 记指标失败不能把限流响应变成 500：429 本身比监控更重要
            log.warn("记录限流指标失败 route={}", route, e);
        }
        log.debug(
                "请求被限流 route={} path={} ex={}",
                route,
                exchange.getRequest().getPath().value(),
                throwable.getClass().getSimpleName());

        if ("redirect".equalsIgnoreCase(fallback.getMode())) {
            return ServerResponse.temporaryRedirect(URI.create(fallback.getRedirect()))
                    .build();
        }
        return ServerResponse.status(responseStatus())
                .contentType(contentType())
                .bodyValue(responseBody());
    }

    private int responseStatus() {
        Integer status = fallback.getResponseStatus();
        return status == null ? 429 : status;
    }

    private String responseBody() {
        String body = fallback.getResponseBody();
        return body == null || body.isBlank() ? DEFAULT_BODY : body;
    }

    private MediaType contentType() {
        String contentType = fallback.getContentType();
        if (contentType == null || contentType.isBlank()) {
            return DEFAULT_CONTENT_TYPE;
        }
        try {
            return MediaType.parseMediaType(contentType);
        } catch (IllegalArgumentException e) {
            return DEFAULT_CONTENT_TYPE;
        }
    }
}
