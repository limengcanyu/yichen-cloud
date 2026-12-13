package com.yichen.payment.dto;

import java.math.BigDecimal;
import java.time.LocalDateTime;

/**
 * 悬着的退款单（UNKNOWN / FAILED），给人工排查用。
 *
 * <p>比 {@code RefundInfoDTO} 多带 {@code failReason} 和 {@code updateTime}：
 * 只有退款单号和人还是得回库翻"为什么失败、卡了多久"，这两个字段决定人工先去查渠道还是先重试。
 */
public record UnsettledRefundItem(
        String refundNo,
        String orderNo,
        String paymentNo,
        BigDecimal amount,
        String status,
        Integer attempts,
        String failReason,
        LocalDateTime updateTime) {}
