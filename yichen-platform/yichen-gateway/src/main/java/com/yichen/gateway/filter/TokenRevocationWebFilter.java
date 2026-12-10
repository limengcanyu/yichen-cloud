package com.yichen.gateway.filter;

import com.yichen.common.core.constant.CommonConstants;
import java.nio.charset.StandardCharsets;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.core.Ordered;
import org.springframework.data.redis.core.ReactiveStringRedisTemplate;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpStatus;
import org.springframework.http.MediaType;
import org.springframework.security.oauth2.jwt.Jwt;
import org.springframework.security.oauth2.jwt.ReactiveJwtDecoder;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ServerWebExchange;
import org.springframework.web.server.WebFilter;
import org.springframework.web.server.WebFilterChain;
import reactor.core.publisher.Mono;

/**
 * 登出后的访问令牌校验。
 * 访问令牌是自包含的 JWT，本身无法撤回，认证服务登出时会把 jti 写入 Redis 黑名单，
 * 这里在鉴权之前先查一次：命中即 401，未命中则放行给后续鉴权链。
 * 令牌本身非法（签名错、过期）时不做处理，交给 Spring Security 返回标准 401。
 */
@Component
public class TokenRevocationWebFilter implements WebFilter, Ordered {

    private static final Logger log = LoggerFactory.getLogger(TokenRevocationWebFilter.class);
    private static final byte[] UNAUTHORIZED_BODY =
            "{\"code\":401,\"message\":\"登录状态已失效，请重新登录\",\"data\":null}".getBytes(StandardCharsets.UTF_8);

    private final ReactiveJwtDecoder jwtDecoder;
    private final ReactiveStringRedisTemplate redisTemplate;

    public TokenRevocationWebFilter(ReactiveJwtDecoder jwtDecoder, ReactiveStringRedisTemplate redisTemplate) {
        this.jwtDecoder = jwtDecoder;
        this.redisTemplate = redisTemplate;
    }

    @Override
    public Mono<Void> filter(ServerWebExchange exchange, WebFilterChain chain) {
        String header = exchange.getRequest().getHeaders().getFirst(HttpHeaders.AUTHORIZATION);
        if (header == null || !header.startsWith(CommonConstants.BEARER_PREFIX)) {
            return chain.filter(exchange);
        }
        String token = header.substring(CommonConstants.BEARER_PREFIX.length());
        return jwtDecoder
                .decode(token)
                .flatMap(jwt -> isRevoked(jwt))
                .defaultIfEmpty(false)
                .onErrorResume(ex -> {
                    log.debug("网关预解析令牌失败，交由鉴权链处理: {}", ex.getMessage());
                    return Mono.just(false);
                })
                .flatMap(revoked -> Boolean.TRUE.equals(revoked) ? reject(exchange) : chain.filter(exchange));
    }

    private Mono<Boolean> isRevoked(Jwt jwt) {
        String key = CommonConstants.REDIS_KEY_ACCESS_TOKEN_REVOKED + jwt.getId();
        return redisTemplate.hasKey(key);
    }

    private Mono<Void> reject(ServerWebExchange exchange) {
        var response = exchange.getResponse();
        response.setStatusCode(HttpStatus.UNAUTHORIZED);
        response.getHeaders().setContentType(MediaType.APPLICATION_JSON);
        return response.writeWith(Mono.just(response.bufferFactory().wrap(UNAUTHORIZED_BODY)));
    }

    /** 必须早于 Spring Security 的过滤器链，否则请求已经通过鉴权 */
    @Override
    public int getOrder() {
        return Ordered.HIGHEST_PRECEDENCE + 10;
    }
}
