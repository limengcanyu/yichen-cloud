package com.yichen.order.dto;

import com.yichen.api.dto.RefundInfoDTO;
import java.math.BigDecimal;
import java.time.LocalDateTime;
import java.util.List;

/**
 * 订单视图。{@code refund} 在待支付订单上恒为 null；已关闭订单对应"关单后支付成功"的自动退款，
 * 已支付订单对应客服/售后退款。列表接口不查退款，避免每单一次远程调用。
 */
public record OrderResponse(
        String orderNo,
        String status,
        BigDecimal totalAmount,
        String paymentNo,
        LocalDateTime createTime,
        List<OrderItemResponse> items,
        RefundInfoDTO refund) {}
