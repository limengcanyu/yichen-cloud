package com.yichen.api.dto;

import jakarta.validation.constraints.DecimalMin;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotNull;

import java.math.BigDecimal;

public record PaymentCreateRequest(@NotBlank(message = "订单号不能为空") String orderNo,
                                   @NotNull(message = "金额不能为空")
                                   @DecimalMin(value = "0.01", message = "金额必须大于 0") BigDecimal amount,
                                   @NotNull(message = "用户 ID 不能为空") Long userId) {
}