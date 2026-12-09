package com.yichen.payment.callback;

import jakarta.validation.constraints.DecimalMin;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotNull;

import java.math.BigDecimal;

/**
 * 渠道异步支付通知。字段顺序无关，签名按 {@link PaymentCallbackSigner#canonical} 的固定顺序拼。
 *
 * @param paymentNo      商户支付单号（我方生成）
 * @param channelTradeNo 渠道流水号
 * @param amount         渠道实收金额，必须与支付单一致
 * @param status         渠道交易状态，只有 SUCCESS 才会推进订单
 * @param timestamp      渠道发送时间（毫秒），用于挡重放
 * @param nonce          渠道一次性随机串，同一 nonce 只接受一次
 */
public record PaymentCallbackRequest(@NotBlank(message = "支付单号不能为空") String paymentNo,
                                     @NotBlank(message = "渠道流水号不能为空") String channelTradeNo,
                                     @NotNull(message = "金额不能为空")
                                     @DecimalMin(value = "0.01", message = "金额必须大于 0") BigDecimal amount,
                                     @NotBlank(message = "交易状态不能为空") String status,
                                     @NotNull(message = "时间戳不能为空") Long timestamp,
                                     @NotBlank(message = "随机串不能为空") String nonce) {
}
