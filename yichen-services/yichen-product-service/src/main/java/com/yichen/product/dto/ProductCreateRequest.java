package com.yichen.product.dto;

import jakarta.validation.constraints.DecimalMin;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotNull;
import jakarta.validation.constraints.Size;

import java.math.BigDecimal;

public record ProductCreateRequest(@NotBlank(message = "商品名称不能为空")
                                   @Size(max = 64, message = "商品名称最长 64 位") String name,
                                   @Size(max = 32, message = "分类最长 32 位") String category,
                                   @NotNull(message = "价格不能为空")
                                   @DecimalMin(value = "0.01", message = "价格必须大于 0") BigDecimal price,
                                   @Size(max = 500, message = "描述最长 500 位") String description) {
}