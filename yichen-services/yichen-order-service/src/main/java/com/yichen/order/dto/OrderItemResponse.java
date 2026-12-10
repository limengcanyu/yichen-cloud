package com.yichen.order.dto;

import java.math.BigDecimal;

public record OrderItemResponse(Long productId, String productName, BigDecimal price, Integer quantity) {}
