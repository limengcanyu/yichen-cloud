package com.yichen.api.dto;

import jakarta.validation.Valid;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotEmpty;

import java.util.List;

public record InventoryDeductRequest(@NotBlank(message = "订单号不能为空") String orderNo,
                                     @NotEmpty(message = "扣减明细不能为空") @Valid List<InventoryItemRequest> items) {
}