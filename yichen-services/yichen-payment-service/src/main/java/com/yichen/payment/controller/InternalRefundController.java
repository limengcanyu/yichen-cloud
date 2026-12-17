package com.yichen.payment.controller;

import com.yichen.api.dto.RefundCreateRequest;
import com.yichen.api.dto.RefundInfoDTO;
import com.yichen.common.core.api.Result;
import com.yichen.payment.dto.UnsettledRefundItem;
import com.yichen.payment.service.RefundQueryRunner;
import com.yichen.payment.service.RefundRetryRunner;
import com.yichen.payment.service.RefundService;
import io.swagger.v3.oas.annotations.Hidden;
import jakarta.validation.Valid;
import java.util.List;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

@Hidden
@RestController
@RequestMapping("/internal/refunds")
public class InternalRefundController {

    private final RefundService refundService;
    private final RefundRetryRunner retryRunner;
    private final RefundQueryRunner queryRunner;

    public InternalRefundController(
            RefundService refundService, RefundRetryRunner retryRunner, RefundQueryRunner queryRunner) {
        this.refundService = refundService;
        this.retryRunner = retryRunner;
        this.queryRunner = queryRunner;
    }

    /** 建退款单（按订单号幂等），订单服务在"关单后收到支付成功"时调用 */
    @PostMapping
    public Result<RefundInfoDTO> create(@Valid @RequestBody RefundCreateRequest request) {
        return Result.ok(refundService.create(request));
    }

    /** 执行退款（模拟渠道）。真实项目由渠道回调驱动，这里手动触发便于验证 */
    @PostMapping("/{refundNo}/mock-refund")
    public Result<RefundInfoDTO> mockRefund(@PathVariable("refundNo") String refundNo) {
        return Result.ok(refundService.execute(refundNo));
    }

    /**
     * 人工收尾"结果未知"的退款单。渠道超时后我们不知道钱退没退，只能人工去渠道后台确认，
     * 然后在这里落定：确实退了传 REFUNDED，确认没退传 FAILED（可以再手工重试）。
     */
    @PostMapping("/{refundNo}/resolve")
    public Result<RefundInfoDTO> resolve(
            @PathVariable("refundNo") String refundNo,
            @RequestParam("status") String status,
            @RequestParam(value = "note", required = false) String note) {
        return Result.ok(refundService.resolveUnknown(refundNo, status, note));
    }

    /** 还有几笔退款悬着没定论（运维看一眼就知道要不要动手） */
    @GetMapping("/unknown/count")
    public Result<Long> unknownCount() {
        return Result.ok(refundService.countUnknown());
    }

    /**
     * 人工把 FAILED 的退款单重新打开（状态回 REQUIRED、attempts 归零），交给自动重试再走一遍。
     *
     * <p>没有这一步，FAILED 就是死单：{@code mock-refund}/{@code execute} 直接拒绝，自动重试也不捞。
     */
    @PostMapping("/{refundNo}/reopen")
    public Result<RefundInfoDTO> reopen(@PathVariable("refundNo") String refundNo) {
        return Result.ok(refundService.reopen(refundNo));
    }

    /**
     * 悬着的退款单清单：UNKNOWN（渠道超时、钱不知道退没退）+ FAILED（自动重试到上限）。
     *
     * <p>原来只有 {@code unknown/count} 一个数字——知道"有 2 笔"，但不知道是哪 2 笔；
     * FAILED 更是一笔都不统计，因为 {@code findRetryable} 只捞 REQUIRED/REFUNDING。
     */
    @GetMapping("/unsettled")
    public Result<List<UnsettledRefundItem>> unsettled(@RequestParam(value = "limit", defaultValue = "50") int limit) {
        return Result.ok(refundService.listUnsettled(limit));
    }

    /**
     * 手工跑一轮退款重试，和定时任务走同一条路径。
     *
     * <p>存在的理由：定时任务是 60 秒一轮且不能手工触发，排障时"再跑一次看看"没法做；
     * 验证脚本也需要一个确定的触发点，否则只能干等。返回本轮扫到几笔、成功几笔、留到下一轮几笔。
     */
    @PostMapping("/retry/run")
    public Result<RefundRetryRunner.Summary> retryNow() {
        return Result.ok(retryRunner.runOnce());
    }

    /**
     * 手工跑一轮退款自动查单，和定时任务走同一条路径。
     *
     * <p>{@code UNKNOWN} 原来只能人工去渠道后台确认再 {@code resolve}；有了查单之后，
     * "再问一次渠道"这件事可以立刻做，不用等 120 秒的调度。
     */
    @PostMapping("/query/run")
    public Result<RefundQueryRunner.Summary> queryNow() {
        return Result.ok(queryRunner.runOnce());
    }

    @GetMapping("/by-order/{orderNo}")
    public Result<RefundInfoDTO> getByOrderNo(@PathVariable("orderNo") String orderNo) {
        return Result.ok(refundService.getByOrderNo(orderNo));
    }
}
