package com.yichen.order.dto;

import com.yichen.api.dto.RefundInfoDTO;
import java.math.BigDecimal;
import java.time.LocalDateTime;
import java.util.List;

/**
 * 订单视图。{@code refund} 在待支付订单上恒为 null；已关闭订单对应"关单后支付成功"的自动退款，
 * 已支付订单对应客服/售后退款。列表接口不查退款，避免每单一次远程调用。
 *
 * <p>{@code settlementStatus} 是给前端看的结算视角状态，由 {@code status} 与 {@code refund} 推导：
 * 订单表里没有"已退款"这个状态，全额退款后 {@code status} 仍然是 {@code PAID}，
 * 只看它会让用户以为钱没退。列表接口不查退款，这里的推导不包含退款信息。
 */
public record OrderResponse(
        String orderNo,
        String status,
        String settlementStatus,
        BigDecimal totalAmount,
        String paymentNo,
        LocalDateTime createTime,
        List<OrderItemResponse> items,
        RefundInfoDTO refund) {}
