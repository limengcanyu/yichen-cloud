package com.yichen.api.dto;

import java.math.BigDecimal;
import java.time.Instant;

/**
 * 退款单快照。订单侧与运维排查都只看这个，不直接依赖支付服务的实体。
 */
public record RefundInfoDTO(
        String refundNo,
        String orderNo,
        String paymentNo,
        BigDecimal amount,
        String status,
        Integer attempts,
        Instant refundTime) {}
