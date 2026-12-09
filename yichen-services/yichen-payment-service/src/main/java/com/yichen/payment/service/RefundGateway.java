package com.yichen.payment.service;

import java.math.BigDecimal;

/**
 * 退款渠道。真实项目对接微信/支付宝的退款 API，这里给一个可注入的模拟实现，
 * 让重试、超时、人工介入这些逻辑能被真实跑到。
 */
public interface RefundGateway {

    /**
     * 发起退款。渠道受理成功即返回；失败抛异常，由调用方记录次数并重试。
     */
    void refund(String refundNo, String paymentNo, BigDecimal amount);
}
