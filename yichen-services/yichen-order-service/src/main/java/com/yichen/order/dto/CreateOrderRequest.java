package com.yichen.order.dto;

import jakarta.validation.Valid;
import jakarta.validation.constraints.NotEmpty;
import jakarta.validation.constraints.Size;

import java.util.List;

public record CreateOrderRequest(@NotEmpty(message = "下单商品不能为空") @Valid List<OrderItemRequest> items,
                                 @Size(max = 200, message = "备注最长 200 位") String remark) {
}