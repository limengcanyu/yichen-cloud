package com.yichen.order.dto;

import java.math.BigDecimal;
import java.time.LocalDateTime;

/**
 * 库存回补重试到顶、需要人工处理的订单。
 *
 * <p>只暴露排查要用的字段：谁（订单号）、试了几次、多少钱、什么时候建的。库存差异要人工去对，
 * 所以金额和时间都得给出来——不然只有订单号还是得回库里翻。
 */
public record StockReleaseStuckItem(
        String orderNo, Integer releaseAttempts, BigDecimal totalAmount, LocalDateTime createTime) {}
