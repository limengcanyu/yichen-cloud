package com.yichen.api.event;

import java.math.BigDecimal;
import java.util.List;

/**
 * 订单创建成功事件。下游（如履约、通知、数据同步）用 orderNo 作为幂等键。
 */
public record OrderCreatedPayload(String orderNo, Long userId, BigDecimal amount, List<OrderItemPayload> items) {
}