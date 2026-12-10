package com.yichen.auth;

import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.cloud.openfeign.EnableFeignClients;

/**
 * 认证服务。只负责"身份"：校验凭证、签发/刷新令牌、登出，
 * 不保存任何业务数据，用户信息通过 Feign 向用户服务获取。
 */
@SpringBootApplication
@EnableFeignClients(basePackages = "com.yichen.api.client")
public class AuthApplication {

    public static void main(String[] args) {
        SpringApplication.run(AuthApplication.class, args);
    }
}
