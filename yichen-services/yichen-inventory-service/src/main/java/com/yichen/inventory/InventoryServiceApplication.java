package com.yichen.inventory;

import org.mybatis.spring.annotation.MapperScan;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.cloud.openfeign.EnableFeignClients;
import org.springframework.scheduling.annotation.EnableScheduling;

@SpringBootApplication
// InventoryReconcileJob 上有 @Scheduled，但只写注解不会跑：没有 @EnableScheduling，
// Boot 根本不注册调度线程池——任务"存在"了五十六分钟，一次都没执行过（第七十九轮发现）
@EnableScheduling
@EnableFeignClients(basePackages = "com.yichen.api.client")
@MapperScan("com.yichen.inventory.mapper")
public class InventoryServiceApplication {

    public static void main(String[] args) {
        SpringApplication.run(InventoryServiceApplication.class, args);
    }
}
