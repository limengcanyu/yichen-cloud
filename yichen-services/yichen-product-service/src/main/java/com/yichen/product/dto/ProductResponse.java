package com.yichen.product.dto;

import java.math.BigDecimal;

public record ProductResponse(Long id, String name, String category, BigDecimal price,
                              String description, String status) {
}