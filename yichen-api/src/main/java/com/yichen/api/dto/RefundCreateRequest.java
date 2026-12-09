package com.yichen.api.dto;

import jakarta.validation.constraints.DecimalMin;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotNull;
import jakarta.validation.constraints.Size;

import java.math.BigDecimal;

/**
 * 退款建单请求。订单号是幂等键：同一订单重复请求只会有一笔退款。
 */
public record RefundCreateRequest(@NotBlank(message = "订单号不能为空") String orderNo,
                                  @NotBlank(message = "支付单号不能为空") String paymentNo,
                                  @NotNull(message = "退款金额不能为空")
                                  @DecimalMin(value = "0.01", message = "退款金额必须大于 0") BigDecimal amount,
                                  @Size(max = 200, message = "退款原因过长") String reason) {
}
