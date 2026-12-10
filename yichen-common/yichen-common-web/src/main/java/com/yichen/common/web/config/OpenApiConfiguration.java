package com.yichen.common.web.config;

import io.swagger.v3.oas.models.Components;
import io.swagger.v3.oas.models.OpenAPI;
import io.swagger.v3.oas.models.info.Info;
import io.swagger.v3.oas.models.security.SecurityRequirement;
import io.swagger.v3.oas.models.security.SecurityScheme;
import io.swagger.v3.oas.models.servers.Server;
import java.util.List;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnClass;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

/**
 * 统一接口文档入口：/swagger-ui.html。
 * 每个服务只需在 application.yml 中声明 springdoc 的分组信息，元数据由这里统一。
 */
@Configuration(proxyBeanMethods = false)
@ConditionalOnClass(OpenAPI.class)
public class OpenApiConfiguration {

    private final String applicationName;
    private final String gatewayUrl;

    public OpenApiConfiguration(
            @Value("${spring.application.name:yichen-cloud}") String applicationName,
            @Value("${yichen.openapi.gateway-url:http://127.0.0.1:8088/api}") String gatewayUrl) {
        this.applicationName = applicationName;
        this.gatewayUrl = gatewayUrl;
    }

    @Bean
    public OpenAPI yichenOpenApi() {
        String schemeName = "bearerAuth";
        return new OpenAPI()
                .info(new Info()
                        // 标题带服务名：网关把 6 份文档聚在一起，导出的 JSON 也要能一眼分清
                        .title(applicationName + " 接口文档")
                        .description("Spring Cloud 2025.1.5 微服务骨架，统一 Bearer Token 鉴权")
                        .version("1.0.0"))
                // 不写 servers 时 springdoc 会填服务自己的地址，容器化下就是 172.x 内网 IP，
                // 浏览器里的 Try it out 直接打不通。统一指向网关，路径前缀 /api 正好对上路由规则
                .servers(List.of(new Server().url(gatewayUrl).description("经网关访问")))
                .addSecurityItem(new SecurityRequirement().addList(schemeName))
                .components(new Components()
                        .addSecuritySchemes(
                                schemeName,
                                new SecurityScheme()
                                        .name(schemeName)
                                        .type(SecurityScheme.Type.HTTP)
                                        .scheme("bearer")
                                        .bearerFormat("JWT")));
    }
}
