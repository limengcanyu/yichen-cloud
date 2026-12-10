package com.yichen.order;

import org.mybatis.spring.annotation.MapperScan;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.cloud.openfeign.EnableFeignClients;
import org.springframework.scheduling.annotation.EnableScheduling;

/**
 * scanBasePackages 额外包含 com.yichen.api：Feign 的降级工厂在契约模块中以组件形式声明，
 * 需要被本服务扫描到才能生效。
 */
@SpringBootApplication(scanBasePackages = {"com.yichen.order", "com.yichen.api"})
@EnableFeignClients(basePackages = "com.yichen.api.client")
@MapperScan("com.yichen.order.mapper")
@EnableScheduling
public class OrderServiceApplication {

    public static void main(String[] args) {
        SpringApplication.run(OrderServiceApplication.class, args);
    }
}
