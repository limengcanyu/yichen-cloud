package com.yichen.payment.service;

import java.math.BigDecimal;
import java.util.concurrent.atomic.AtomicInteger;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.core.env.Environment;
import org.springframework.stereotype.Component;

/**
 * 模拟退款渠道。默认永远成功；把 {@code yichen.refund.mock-fail-times} 调大可以让前 N 次失败，
 * 用来验证「失败 → 计数 → 定时重试 → 成功」这条链真的能走通。
 */
@Component
public class MockRefundGateway implements RefundGateway {

    private static final Logger log = LoggerFactory.getLogger(MockRefundGateway.class);

    private final AtomicInteger calls = new AtomicInteger();
    private final Environment environment;

    public MockRefundGateway(Environment environment) {
        this.environment = environment;
    }

    @Override
    public void refund(String refundNo, String paymentNo, BigDecimal amount) {
        // 两个开关都每请求现读 Environment：Nacos 改完立刻生效，验证脚本才能在运行中
        // 制造"渠道慢"和"渠道失败"，不用重启
        int mockFailTimes = environment.getProperty("yichen.refund.mock-fail-times", Integer.class, 0);
        long mockDelayMillis = environment.getProperty("yichen.refund.mock-delay-millis", Long.class, 0L);
        int call = calls.incrementAndGet();
        if (call <= mockFailTimes) {
            throw new IllegalStateException("模拟渠道退款失败（第 " + call + " 次）");
        }
        if (mockDelayMillis > 0) {
            log.warn("模拟渠道退款延迟 {} ms（验证调用方超时用） refundNo={}", mockDelayMillis, refundNo);
            try {
                Thread.sleep(mockDelayMillis);
            } catch (InterruptedException ex) {
                Thread.currentThread().interrupt();
                throw new IllegalStateException("渠道调用被中断", ex);
            }
        }
        log.info("渠道退款成功 refundNo={} paymentNo={} amount={}", refundNo, paymentNo, amount);
    }
}
