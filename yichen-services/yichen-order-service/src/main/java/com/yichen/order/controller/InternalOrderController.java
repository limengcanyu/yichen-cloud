package com.yichen.order.controller;

import com.yichen.api.dto.OrderStatusDTO;
import com.yichen.common.core.api.Result;
import com.yichen.order.dto.StockReleaseStuckItem;
import com.yichen.order.job.OrderTimeoutCloseJob;
import com.yichen.order.service.OrderService;
import java.util.List;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.core.env.Environment;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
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

    private final OrderTimeoutCloseJob closeJob;

    private final Environment environment;

    public InternalOrderController(OrderService orderService, OrderTimeoutCloseJob closeJob, Environment environment) {
        this.orderService = orderService;
        this.closeJob = closeJob;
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

    /**
     * 手动跑一轮库存回补。
     *
     * <p>定时任务 60 秒一轮、批量 50，验证脚本要复现"重试到顶"的场景等不起；
     * 参数化之后可以用 2~3 单、attempts=1 立刻看到效果。
     */
    @PostMapping("/stock-release/retry")
    public Result<OrderTimeoutCloseJob.StockReleaseRetryResult> retryStockRelease(
            @RequestParam(value = "maxAttempts", defaultValue = "5") int maxAttempts,
            @RequestParam(value = "limit", defaultValue = "50") int limit) {
        return Result.ok(closeJob.retryStockRelease(maxAttempts, limit));
    }

    /**
     * 人工把回补次数到顶的订单重新打开（attempts 归零），下一轮定时任务会重新捡起它。
     *
     * <p>没有这一步，{@code stock-release/retry} 只捞 {@code attempts < maxAttempts}，
     * 毒单虽然能列出来，但没有任何办法让它回到自动重试队列。
     */
    @PostMapping("/stock-release/{orderNo}/reopen")
    public Result<Boolean> reopenStockRelease(@PathVariable("orderNo") String orderNo) {
        orderService.reopenStockRelease(orderNo);
        return Result.ok(true);
    }

    /**
     * 重试到顶、需要人工处理的单。
     *
     * <p>回补任务只捞 {@code release_attempts < maxAttempts} 的，到顶之后就被静默跳过了——
     * 没有这个出口，库存差异永远没人知道。这个接口就是"留给人工"的落地形式。
     */
    @GetMapping("/stock-release/stuck")
    public Result<List<StockReleaseStuckItem>> stuckStockRelease(
            @RequestParam(value = "maxAttempts", defaultValue = "5") int maxAttempts,
            @RequestParam(value = "limit", defaultValue = "50") int limit) {
        return Result.ok(orderService.listStockReleaseStuck(maxAttempts, limit));
    }
}
