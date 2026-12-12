package com.yichen.order.controller;

import com.yichen.api.dto.OrderStatusDTO;
import com.yichen.common.core.api.Result;
import com.yichen.order.service.OrderService;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.core.env.Environment;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

/**
 * 服务间内部接口。走 {@code /internal/**}，由 {@code InternalApiKeyFilter} 校验 X-Internal-Key，
 * 不经过 JWT——对账任务没有用户上下文。
 */
@RestController
@RequestMapping("/internal/orders")
public class InternalOrderController {

    private static final Logger log = LoggerFactory.getLogger(InternalOrderController.class);

    private final OrderService orderService;

    private final Environment environment;

    public InternalOrderController(OrderService orderService, Environment environment) {
        this.orderService = orderService;
        this.environment = environment;
    }

    /** 库存对账用：这条 DEDUCT 流水对应的订单在不在 */
    @GetMapping("/{orderNo}/exists")
    public Result<Boolean> exists(@PathVariable("orderNo") String orderNo) {
        return Result.ok(orderService.exists(orderNo));
    }

    /** 支付服务清理僵尸单用：订单还在等付款、还是已经关了 */
    @GetMapping("/{orderNo}/status")
    public Result<OrderStatusDTO> status(@PathVariable("orderNo") String orderNo) {
        // 每次请求现读：Nacos 改完立刻生效，不用重启（验证脚本要在运行中制造"下游慢"）
        long statusDelayMillis = environment.getProperty("yichen.order.internal.status-delay-millis", Long.class, 0L);
        if (statusDelayMillis > 0) {
            log.warn("订单状态查询被延迟 {} ms（验证调用方超时用） orderNo={}", statusDelayMillis, orderNo);
            try {
                Thread.sleep(statusDelayMillis);
            } catch (InterruptedException ex) {
                Thread.currentThread().interrupt();
            }
        }
        return Result.ok(orderService.statusOf(orderNo));
    }
}
