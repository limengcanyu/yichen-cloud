package com.yichen.payment.callback;

import java.math.BigDecimal;

/**
 * 回调处理结果。{@code duplicated=true} 表示这笔通知之前已经处理过（渠道重试），
 * 渠道侧看到成功响应后应停止重发。
 */
public record PaymentCallbackAck(String paymentNo,
                                 String orderNo,
                                 BigDecimal amount,
                                 String status,
                                 boolean accepted,
                                 boolean duplicated) {

    public static PaymentCallbackAck ignored(PaymentCallbackRequest request) {
        return new PaymentCallbackAck(request.paymentNo(), null, request.amount(), request.status(), false, false);
    }
}
