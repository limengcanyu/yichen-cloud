package com.yichen.api.dto;

import java.math.BigDecimal;

/**
 * 商品快照。下单时以此为准计算金额，避免前端传入价格。
 */
public record ProductDTO(Long id, String name, BigDecimal price, String status) {

    public boolean onSale() {
        return "ON_SALE".equals(status);
    }
}
