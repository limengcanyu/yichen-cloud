package com.yichen.payment.controller;

import com.yichen.api.dto.PaymentCloseResult;
import com.yichen.api.dto.PaymentCreateRequest;
import com.yichen.api.dto.PaymentCreateResponse;
import com.yichen.api.dto.PaymentInfoDTO;
import com.yichen.common.core.api.Result;
import com.yichen.payment.service.PaymentService;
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
@RequestMapping("/internal/payments")
public class InternalPaymentController {

    private final PaymentService paymentService;

    public InternalPaymentController(PaymentService paymentService) {
        this.paymentService = paymentService;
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

    /** 供订单服务超时关单：先问渠道，确认没收到钱才把支付单关死 */
    @PostMapping("/by-order/{orderNo}/close")
    public Result<PaymentCloseResult> closeByOrderNo(@PathVariable("orderNo") String orderNo) {
        return Result.ok(paymentService.closeForOrder(orderNo));
    }
}
