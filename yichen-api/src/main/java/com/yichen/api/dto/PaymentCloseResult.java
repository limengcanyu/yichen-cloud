package com.yichen.api.dto;

import java.math.BigDecimal;

/**
 * 关单前的支付单关闭结果。
 *
 * <p>订单服务超时关单时先调一次关闭，用它来回答一个问题：这单现在到底能不能关。
 *
 * <ul>
 *   <li>{@code status=CLOSED} / {@code closed=true}：支付单已经关死，可以放心关单；
 *   <li>{@code status=PAID}：钱已经收了（回调刚到，或查渠道查到已收款），不许关单，改成补付；
 *   <li>{@code status=WAIT_PAY}：关闭没成功（并发改动），这一轮先跳过；
 *   <li>返回 {@code null}：这个订单压根没有支付单，可以关。
 * </ul>
 */
public record PaymentCloseResult(String paymentNo, String orderNo, BigDecimal amount, String status, boolean closed) {

    public boolean paid() {
        return "PAID".equals(status);
    }
}
