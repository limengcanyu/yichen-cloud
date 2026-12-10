package com.yichen.payment.controller;

import com.yichen.api.dto.RefundCreateRequest;
import com.yichen.api.dto.RefundInfoDTO;
import com.yichen.common.core.api.Result;
import com.yichen.payment.service.RefundService;
import io.swagger.v3.oas.annotations.Hidden;
import jakarta.validation.Valid;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@Hidden
@RestController
@RequestMapping("/internal/refunds")
public class InternalRefundController {

    private final RefundService refundService;

    public InternalRefundController(RefundService refundService) {
        this.refundService = refundService;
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

    @GetMapping("/by-order/{orderNo}")
    public Result<RefundInfoDTO> getByOrderNo(@PathVariable("orderNo") String orderNo) {
        return Result.ok(refundService.getByOrderNo(orderNo));
    }
}
