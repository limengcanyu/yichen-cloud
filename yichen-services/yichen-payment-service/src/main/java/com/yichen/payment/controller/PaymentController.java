package com.yichen.payment.controller;

import com.yichen.common.core.api.Result;
import com.yichen.payment.dto.PaymentResponse;
import com.yichen.payment.service.PaymentService;
import io.swagger.v3.oas.annotations.Operation;
import io.swagger.v3.oas.annotations.tags.Tag;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@Tag(name = "支付", description = "支付单查询与模拟支付")
@RestController
@RequestMapping("/payments")
public class PaymentController {

    private final PaymentService paymentService;

    public PaymentController(PaymentService paymentService) {
        this.paymentService = paymentService;
    }

    @Operation(summary = "支付单详情")
    @GetMapping("/{paymentNo}")
    public Result<PaymentResponse> detail(@PathVariable("paymentNo") String paymentNo) {
        return Result.ok(paymentService.getByPaymentNo(paymentNo));
    }

    @Operation(summary = "模拟支付成功（对接真实渠道时替换为异步回调）")
    @PostMapping("/{paymentNo}/mock-pay")
    public Result<PaymentResponse> mockPay(@PathVariable("paymentNo") String paymentNo) {
        return Result.ok(paymentService.mockPay(paymentNo));
    }
}
