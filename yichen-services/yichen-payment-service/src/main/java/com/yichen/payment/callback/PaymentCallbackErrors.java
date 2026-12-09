package com.yichen.payment.callback;

import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;

/**
 * 回调专用错误。签名/时间戳问题统一用 5006，避免把"该渠道被伪造"和"支付单不存在"混在一起。
 */
final class PaymentCallbackErrors {

    private PaymentCallbackErrors() {
    }

    static BizException invalid(String message) {
        return new BizException(ErrorCode.PAYMENT_CALLBACK_INVALID, message);
    }
}
