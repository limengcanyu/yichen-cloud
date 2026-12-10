package com.yichen.gateway.config;

import com.yichen.common.security.config.JwtProperties;
import javax.crypto.SecretKey;
import javax.crypto.spec.SecretKeySpec;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.http.HttpMethod;
import org.springframework.security.config.Customizer;
import org.springframework.security.config.annotation.web.reactive.EnableWebFluxSecurity;
import org.springframework.security.config.web.server.ServerHttpSecurity;
import org.springframework.security.oauth2.jose.jws.MacAlgorithm;
import org.springframework.security.oauth2.jwt.NimbusReactiveJwtDecoder;
import org.springframework.security.oauth2.jwt.ReactiveJwtDecoder;
import org.springframework.security.web.server.SecurityWebFilterChain;

/**
 * 网关安全策略：
 * 1. 只做"是否登录"的判断，角色校验交给各业务服务，避免网关与业务权限耦合；
 * 2. 白名单仅限登录、刷新令牌、健康检查与接口文档；
 * 3. 其余请求一律需要有效 JWT，验签失败直接 401，不进入路由。
 */
@Configuration(proxyBeanMethods = false)
@EnableWebFluxSecurity
public class GatewaySecurityConfiguration {

    @Bean
    public ReactiveJwtDecoder reactiveJwtDecoder(JwtProperties jwtProperties) {
        SecretKey key = new SecretKeySpec(jwtProperties.decodedSecret(), "HmacSHA256");
        return NimbusReactiveJwtDecoder.withSecretKey(key)
                .macAlgorithm(MacAlgorithm.HS256)
                .build();
    }

    @Bean
    public SecurityWebFilterChain securityWebFilterChain(ServerHttpSecurity http) {
        return http.csrf(ServerHttpSecurity.CsrfSpec::disable)
                .httpBasic(ServerHttpSecurity.HttpBasicSpec::disable)
                .formLogin(ServerHttpSecurity.FormLoginSpec::disable)
                .logout(ServerHttpSecurity.LogoutSpec::disable)
                .authorizeExchange(exchange -> exchange.pathMatchers(HttpMethod.OPTIONS)
                        .permitAll()
                        // 注册是未登录用户的入口，必须和登录一起放行，否则新用户永远拿不到 token
                        .pathMatchers(HttpMethod.POST, "/api/users/register")
                        .permitAll()
                        .pathMatchers("/api/auth/login", "/api/auth/refresh")
                        .permitAll()
                        // 支付渠道异步通知：渠道没有我们的 JWT，安全性靠请求头签名（验签在支付服务内完成）
                        .pathMatchers(HttpMethod.POST, "/api/payments/callback/**")
                        .permitAll()
                        .pathMatchers("/actuator/health/**", "/actuator/info", "/actuator/prometheus")
                        .permitAll()
                        .pathMatchers("/v3/api-docs/**", "/swagger-ui/**", "/swagger-ui.html", "/webjars/**")
                        .permitAll()
                        // 聚合文档：/docs/<服务>/v3/api-docs 转发到各服务的 /v3/api-docs
                        // 文档本身不含业务数据，放行才能在没有 token 的浏览里正常加载
                        .pathMatchers("/docs/**")
                        .permitAll()
                        .anyExchange()
                        .authenticated())
                .oauth2ResourceServer(oauth2 -> oauth2.jwt(Customizer.withDefaults()))
                .build();
    }
}
