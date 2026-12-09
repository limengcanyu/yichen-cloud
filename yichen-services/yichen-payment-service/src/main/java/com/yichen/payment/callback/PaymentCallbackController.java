package com.yichen.payment.callback;

import com.yichen.common.core.api.Result;
import jakarta.validation.Valid;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

/**
 * 支付渠道异步回调。网关白名单放行（渠道没有我们的 JWT），安全性由签名保证。
 * 签名放请求头 {@code X-Pay-Signature}，缺失时按 5006 拒绝，而不是 400，避免暴露校验细节。
 */
@RestController
@RequestMapping("/payments/callback")
public class PaymentCallbackController {

    private final PaymentCallbackService callbackService;

    public PaymentCallbackController(PaymentCallbackService callbackService) {
        this.callbackService = callbackService;
    }

    @PostMapping("/{channel}")
    public Result<PaymentCallbackAck> callback(@PathVariable("channel") String channel,
                                               @RequestHeader(value = "X-Pay-Signature", required = false)
                                               String signature,
                                               @Valid @RequestBody PaymentCallbackRequest request) {
        return Result.ok(callbackService.handle(channel, request, signature));
    }
}
