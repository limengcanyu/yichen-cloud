package com.yichen.gateway;

import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;

/**
 * 网关只做"入口三件事"：鉴权、路由、横切治理（限流/熔断/CORS）。
 * 任何业务逻辑都不应该出现在这里。
 */
@SpringBootApplication
public class YichenGatewayApplication {

    public static void main(String[] args) {
        SpringApplication.run(YichenGatewayApplication.class, args);
    }
}
