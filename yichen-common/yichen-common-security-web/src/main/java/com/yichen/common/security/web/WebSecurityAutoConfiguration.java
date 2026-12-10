package com.yichen.common.security.web;

import com.yichen.common.core.enums.ErrorCode;
import jakarta.servlet.Filter;
import jakarta.servlet.http.HttpServletResponse;
import org.springframework.boot.autoconfigure.AutoConfiguration;
import org.springframework.boot.autoconfigure.condition.ConditionalOnClass;
import org.springframework.boot.autoconfigure.condition.ConditionalOnMissingBean;
import org.springframework.boot.autoconfigure.condition.ConditionalOnWebApplication;
import org.springframework.boot.context.properties.EnableConfigurationProperties;
import org.springframework.context.annotation.Bean;
import org.springframework.security.config.annotation.method.configuration.EnableMethodSecurity;
import org.springframework.security.config.annotation.web.builders.HttpSecurity;
import org.springframework.security.config.annotation.web.configurers.AbstractHttpConfigurer;
import org.springframework.security.config.http.SessionCreationPolicy;
import org.springframework.security.oauth2.server.resource.authentication.JwtAuthenticationConverter;
import org.springframework.security.oauth2.server.resource.authentication.JwtGrantedAuthoritiesConverter;
import org.springframework.security.web.SecurityFilterChain;
import org.springframework.security.web.access.intercept.AuthorizationFilter;

/**
 * 业务服务统一的安全基线：
 * 1. 无状态 JWT 资源服务器，角色声明 roles -> ROLE_* 权限；
 * 2. actuator / 接口文档 / 服务自定义放行路径 + /internal/**（由密钥过滤器把关）；
 * 3. 401/403 统一 JSON 结构。
 */
@AutoConfiguration
@ConditionalOnWebApplication(type = ConditionalOnWebApplication.Type.SERVLET)
@ConditionalOnClass(name = "jakarta.servlet.Filter")
@EnableConfigurationProperties(ServiceSecurityProperties.class)
@EnableMethodSecurity
public class WebSecurityAutoConfiguration {

    @Bean
    @ConditionalOnMissingBean
    public SecurityFilterChain securityFilterChain(
            HttpSecurity http,
            ServiceSecurityProperties securityProperties,
            JwtAuthenticationConverter jwtAuthenticationConverter)
            throws Exception {
        Filter internalApiKeyFilter = new InternalApiKeyFilter(securityProperties);
        Filter userContextFilter = new UserContextFilter();

        http.csrf(AbstractHttpConfigurer::disable)
                .httpBasic(AbstractHttpConfigurer::disable)
                .formLogin(AbstractHttpConfigurer::disable)
                .logout(AbstractHttpConfigurer::disable)
                .sessionManagement(session -> session.sessionCreationPolicy(SessionCreationPolicy.STATELESS))
                .authorizeHttpRequests(authorize -> {
                    authorize
                            .requestMatchers("/actuator/health/**", "/actuator/info", "/actuator/prometheus")
                            .permitAll();
                    authorize
                            .requestMatchers(
                                    "/v3/api-docs/**", "/swagger-ui/**", "/swagger-ui.html", "/doc.html", "/error")
                            .permitAll();
                    if (!securityProperties.getPermitPaths().isEmpty()) {
                        authorize
                                .requestMatchers(
                                        securityProperties.getPermitPaths().toArray(String[]::new))
                                .permitAll();
                    }
                    authorize.requestMatchers("/internal/**").permitAll();
                    authorize.anyRequest().authenticated();
                })
                .oauth2ResourceServer(oauth2 -> oauth2.jwt(
                                jwt -> jwt.jwtAuthenticationConverter(jwtAuthenticationConverter))
                        .authenticationEntryPoint((request, response, exception) -> SecurityResponseWriter.write(
                                response, HttpServletResponse.SC_UNAUTHORIZED, ErrorCode.UNAUTHORIZED, "登录状态无效或已过期"))
                        .accessDeniedHandler((request, response, exception) -> SecurityResponseWriter.write(
                                response, HttpServletResponse.SC_FORBIDDEN, ErrorCode.FORBIDDEN, "无权访问该资源")))
                .addFilterBefore(internalApiKeyFilter, AuthorizationFilter.class)
                .addFilterBefore(userContextFilter, AuthorizationFilter.class);

        return http.build();
    }

    @Bean
    @ConditionalOnMissingBean
    public JwtAuthenticationConverter jwtAuthenticationConverter() {
        JwtGrantedAuthoritiesConverter authoritiesConverter = new JwtGrantedAuthoritiesConverter();
        authoritiesConverter.setAuthoritiesClaimName("roles");
        authoritiesConverter.setAuthorityPrefix("ROLE_");
        JwtAuthenticationConverter converter = new JwtAuthenticationConverter();
        converter.setJwtGrantedAuthoritiesConverter(authoritiesConverter);
        return converter;
    }
}
