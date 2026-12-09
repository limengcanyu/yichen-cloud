package com.yichen.payment.service;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

import java.math.BigDecimal;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * 模拟退款渠道。默认永远成功；把 {@code yichen.refund.mock-fail-times} 调大可以让前 N 次失败，
 * 用来验证「失败 → 计数 → 定时重试 → 成功」这条链真的能走通。
 */
@Component
public class MockRefundGateway implements RefundGateway {

    private static final Logger log = LoggerFactory.getLogger(MockRefundGateway.class);

    private final AtomicInteger calls = new AtomicInteger();

    @Value("${yichen.refund.mock-fail-times:0}")
    private int mockFailTimes;

    @Override
    public void refund(String refundNo, String paymentNo, BigDecimal amount) {
        int call = calls.incrementAndGet();
        if (call <= mockFailTimes) {
            throw new IllegalStateException("模拟渠道退款失败（第 " + call + " 次）");
        }
        log.info("渠道退款成功 refundNo={} paymentNo={} amount={}", refundNo, paymentNo, amount);
    }
}
