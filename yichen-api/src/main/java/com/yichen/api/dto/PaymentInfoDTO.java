package com.yichen.api.dto;

import java.math.BigDecimal;
import java.time.Instant;

/**
 * 支付单状态快照，供订单侧对账补偿使用（只读，不参与下单链路）。
 */
public record PaymentInfoDTO(String paymentNo, String orderNo, BigDecimal amount, String status, Instant payTime) {
}