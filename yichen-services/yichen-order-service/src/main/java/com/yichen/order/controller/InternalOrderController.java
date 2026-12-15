package com.yichen.order.controller;

import com.yichen.api.dto.OrderStatusDTO;
import com.yichen.common.core.api.Result;
import com.yichen.order.dto.OrderEventOutboxItem;
import com.yichen.order.dto.StockReleaseStuckItem;
import com.yichen.order.job.OrderEventOutboxCleanupJob;
import com.yichen.order.job.OrderTimeoutCloseJob;
import com.yichen.order.service.OrderEventOutboxService;
import com.yichen.order.service.OrderService;
import java.util.List;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.core.env.Environment;
import org.springframework.scheduling.TaskScheduler;
import org.springframework.scheduling.concurrent.ThreadPoolTaskScheduler;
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

    private final OrderEventOutboxService outboxService;
    private final OrderEventOutboxCleanupJob outboxCleanupJob;
    private final TaskScheduler taskScheduler;

    public InternalOrderController(
            OrderService orderService,
            OrderTimeoutCloseJob closeJob,
            Environment environment,
            OrderEventOutboxService outboxService,
            OrderEventOutboxCleanupJob outboxCleanupJob,
            TaskScheduler taskScheduler) {
        this.orderService = orderService;
        this.closeJob = closeJob;
        this.environment = environment;
        this.outboxService = outboxService;
        this.outboxCleanupJob = outboxCleanupJob;
        this.taskScheduler = taskScheduler;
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
     * 重试用尽、只能人工处理的订单事件。
     *
     * <p>和库存回补毒单、退款 FAILED 是同一类缺口：自动重试放弃之后，如果连清单都没有，
     * 这事就等于消失了——商品销量永远少算，还没人知道是哪几单。
     */
    @GetMapping("/events/dead")
    public Result<List<OrderEventOutboxItem>> deadEvents(
            @RequestParam(value = "limit", defaultValue = "100") int limit) {
        return Result.ok(outboxService.findDeadViews(limit));
    }

    /** 把 DEAD 的事件重新打开，交给中继再投一次（次数归零、立刻可投） */
    @PostMapping("/events/reopen")
    public Result<Integer> reopenEvents(@RequestParam(value = "limit", defaultValue = "100") int limit) {
        int reopened = outboxService.reopenDead(limit);
        log.info("订单事件重新打开待投递 count={}", reopened);
        return Result.ok(reopened);
    }

    /**
     * 手动跑一轮 outbox 清理（定时任务 10 分钟一轮，验证脚本等不起）。
     *
     * <p>只删超过保留期、且已投递成功的行；PENDING / DEAD 一律不动。
     */
    @PostMapping("/events/cleanup")
    public Result<Integer> cleanupEvents(@RequestParam(value = "batches", defaultValue = "5") int batches) {
        int deleted = outboxCleanupJob.cleanupNow(batches);
        log.info("手动触发 outbox 清理 删除={}", deleted);
        return Result.ok(deleted);
    }

    /** 当前积压：pending 是"还会自己好"，dead 是"只能人工" */
    @GetMapping("/events/summary")
    public Result<OutboxSummary> outboxSummary() {
        return Result.ok(new OutboxSummary(
                outboxService.countByStatus(OrderEventOutboxService.STATUS_PENDING),
                outboxService.countByStatus(OrderEventOutboxService.STATUS_DEAD),
                outboxService.countByStatus(OrderEventOutboxService.STATUS_SENT)));
    }

    /** outbox 三个状态的数量 */
    public record OutboxSummary(long pending, long dead, long sent) {}

    /**
     * 调度线程池的实测状态。
     *
     * <p>为什么要有这个接口：{@code pool-size} 写在 yml 里、"看起来配了"不等于真生效——
     * 换了个 {@link TaskScheduler} 实现、或者有人又注册了一个同类型 bean，
     * 都会让它悄悄退回单线程，而单线程的症状（关单晚几分钟）只在故障时才显现。
     * 验证脚本直接读这里，比查配置文件可靠。
     */
    @GetMapping("/scheduler")
    public Result<SchedulerView> scheduler() {
        if (taskScheduler instanceof ThreadPoolTaskScheduler pool) {
            return Result.ok(new SchedulerView(pool.getPoolSize(), pool.getThreadNamePrefix(), pool.getActiveCount()));
        }
        return Result.ok(new SchedulerView(-1, taskScheduler.getClass().getSimpleName(), -1));
    }

    /** 调度线程池：池大小 / 线程名前缀 / 当前在跑的任务数 */
    public record SchedulerView(int poolSize, String threadNamePrefix, int activeCount) {}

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
