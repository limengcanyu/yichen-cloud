package com.yichen.inventory.dto;

import java.time.LocalDateTime;

/**
 * 库存流水视图。排查"这个订单为什么扣了这么多/回补了几次"时看它，不用进库。
 */
public record InventoryFlowResponse(String orderNo, Long productId, Integer quantity, String type,
                                    LocalDateTime createTime) {
}