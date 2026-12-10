package com.yichen.api.dto;

/**
 * 库存扣减结果。success=false 时 message 说明是哪个商品不足，便于前端直接提示。
 */
public record InventoryDeductResponse(String orderNo, boolean success, String message) {}
