package com.yichen.order.dto;

import jakarta.validation.constraints.Max;
import jakarta.validation.constraints.Min;
import jakarta.validation.constraints.NotNull;

public record OrderItemRequest(@NotNull(message = "商品 ID 不能为空") Long productId,
                               @NotNull(message = "数量不能为空")
                               @Min(value = 1, message = "数量必须大于 0")
                               @Max(value = 999, message = "单次最多购买 999 件") Integer quantity) {
}