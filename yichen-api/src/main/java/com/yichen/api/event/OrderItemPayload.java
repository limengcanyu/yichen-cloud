package com.yichen.api.event;

import java.math.BigDecimal;

public record OrderItemPayload(Long productId, String productName, Integer quantity, BigDecimal price) {
}