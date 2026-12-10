package com.yichen.gateway.filter;

import com.yichen.common.core.constant.CommonConstants;
import java.util.HashMap;
import java.util.Map;
import org.springframework.cloud.gateway.filter.GatewayFilterChain;
import org.springframework.cloud.gateway.filter.GlobalFilter;
import org.springframework.core.Ordered;
import org.springframework.http.server.reactive.ServerHttpRequest;
import org.springframework.security.oauth2.server.resource.authentication.JwtAuthenticationToken;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ServerWebExchange;
import reactor.core.publisher.Mono;

/**
 * 把已验签的用户身份下发给下游服务（X-User-Id / X-Username / X-User-Roles）。
 * 下游无需再解析一次令牌即可拿到用户，同时保留 Authorization 头供其做二次校验。
 */
@Component
public class UserHeaderGlobalFilter implements GlobalFilter, Ordered {

    @Override
    public Mono<Void> filter(ServerWebExchange exchange, GatewayFilterChain chain) {
        return exchange.getPrincipal()
                .filter(JwtAuthenticationToken.class::isInstance)
                .cast(JwtAuthenticationToken.class)
                .map(this::buildHeaders)
                .defaultIfEmpty(Map.of())
                .flatMap(headers -> {
                    if (headers.isEmpty()) {
                        return chain.filter(exchange);
                    }
                    ServerHttpRequest request = exchange.getRequest()
                            .mutate()
                            .headers(httpHeaders -> headers.forEach(httpHeaders::set))
                            .build();
                    return chain.filter(exchange.mutate().request(request).build());
                });
    }

    private Map<String, String> buildHeaders(JwtAuthenticationToken authentication) {
        Map<String, String> headers = new HashMap<>(4);
        headers.put(CommonConstants.HEADER_USER_ID, authentication.getToken().getSubject());
        String username = authentication.getToken().getClaimAsString("username");
        if (username != null) {
            headers.put(CommonConstants.HEADER_USERNAME, username);
        }
        var roles = authentication.getToken().getClaimAsStringList("roles");
        if (roles != null && !roles.isEmpty()) {
            headers.put(CommonConstants.HEADER_ROLES, String.join(",", roles));
        }
        return headers;
    }

    @Override
    public int getOrder() {
        // 在路由转发（NettyRoutingFilter）之前执行
        return Ordered.HIGHEST_PRECEDENCE + 100;
    }
}
