package com.yichen.payment;

import org.mybatis.spring.annotation.MapperScan;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.cloud.openfeign.EnableFeignClients;
import org.springframework.scheduling.annotation.EnableScheduling;

/**
 * scanBasePackages 额外包含 com.yichen.api：Feign 的降级工厂在契约模块中以组件形式声明。
 *
 * <p>不打开 circuitbreaker 时这不重要——legacy 模式会在 FeignClientFactoryBean 内部直接
 * new 一个工厂。一旦打开，{@code FeignCircuitBreakerTargeter} 会按类型去容器里找
 * fallbackFactory bean，找不到就启动失败：{@code No fallbackFactory instance of type ...
 * found for feign client orderInternalClient}。
 */
@SpringBootApplication(scanBasePackages = {"com.yichen.payment", "com.yichen.api"})
@EnableFeignClients(basePackages = "com.yichen.api.client")
@EnableScheduling
@MapperScan("com.yichen.payment.mapper")
public class PaymentServiceApplication {

    public static void main(String[] args) {
        SpringApplication.run(PaymentServiceApplication.class, args);
    }
}
