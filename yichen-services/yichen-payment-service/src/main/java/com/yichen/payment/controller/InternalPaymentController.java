package com.yichen.payment.controller;

import com.yichen.api.dto.PaymentCloseResult;
import com.yichen.api.dto.PaymentCreateRequest;
import com.yichen.api.dto.PaymentCreateResponse;
import com.yichen.api.dto.PaymentInfoDTO;
import com.yichen.common.core.api.Result;
import com.yichen.payment.dto.ZombieCleanupResult;
import com.yichen.payment.job.PaymentZombieCleanupJob;
import com.yichen.payment.service.PaymentQueryRunner;
import com.yichen.payment.service.PaymentService;
import io.swagger.v3.oas.annotations.Hidden;
import jakarta.validation.Valid;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

@Hidden
@RestController
@RequestMapping("/internal/payments")
public class InternalPaymentController {

    /** 和 application.yml 里的默认值保持一致，避免两处口径不一 */
    private static final long DEFAULT_CLEANUP_MIN_AGE_MINUTES = 60L;

    private static final int DEFAULT_CLEANUP_MAX_BATCHES = 5;

    private final PaymentService paymentService;
    private final PaymentZombieCleanupJob zombieCleanupJob;
    private final PaymentQueryRunner queryRunner;

    public InternalPaymentController(
            PaymentService paymentService, PaymentZombieCleanupJob zombieCleanupJob, PaymentQueryRunner queryRunner) {
        this.paymentService = paymentService;
        this.zombieCleanupJob = zombieCleanupJob;
        this.queryRunner = queryRunner;
    }

    @PostMapping
    public Result<PaymentCreateResponse> create(@Valid @RequestBody PaymentCreateRequest request) {
        return Result.ok(paymentService.create(request));
    }

    /** 供订单服务对账：事件可能丢失，这里能查到支付服务里的真实状态 */
    @GetMapping("/by-order/{orderNo}")
    public Result<PaymentInfoDTO> getByOrderNo(@PathVariable("orderNo") String orderNo) {
        return Result.ok(paymentService.getInfoByOrderNo(orderNo));
    }

    /**
     * 手动触发存量僵尸支付单清理。定时任务每 5 分钟跑一次，这个接口给验证脚本和运维用。
     *
     * <p>{@code minAgeMinutes} 可以传小值来验证短窗口场景；不传就用配置里的默认值。
     */
    @PostMapping("/zombies/cleanup")
    public Result<ZombieCleanupResult> cleanupZombies(
            @RequestParam(value = "minAgeMinutes", required = false) Long minAgeMinutes,
            @RequestParam(value = "maxBatches", required = false) Integer maxBatches,
            @RequestParam(value = "batchSize", required = false) Integer batchSize) {
        long minAge = minAgeMinutes == null ? DEFAULT_CLEANUP_MIN_AGE_MINUTES : minAgeMinutes;
        int batches = maxBatches == null ? DEFAULT_CLEANUP_MAX_BATCHES : maxBatches;
        return Result.ok(
                batchSize == null
                        ? zombieCleanupJob.cleanup(minAge, batches)
                        : zombieCleanupJob.cleanup(minAge, batches, batchSize));
    }

    /** 供订单服务超时关单：先问渠道，确认没收到钱才把支付单关死 */
    @PostMapping("/by-order/{orderNo}/close")
    public Result<PaymentCloseResult> closeByOrderNo(@PathVariable("orderNo") String orderNo) {
        return Result.ok(paymentService.closeForOrder(orderNo));
    }

    /**
     * 手动跑一轮主动查单。定时任务每 60 秒一次，这个接口给验证脚本和运维用——
     * 尤其是"渠道变慢时单轮会不会超预算"这种场景，等固定调度等不准。
     */
    @PostMapping("/query/run")
    public Result<PaymentQueryRunner.Summary> queryNow() {
        return Result.ok(queryRunner.runOnce());
    }
}
