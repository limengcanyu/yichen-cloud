package com.yichen.payment.metrics;

import static org.assertj.core.api.Assertions.assertThat;

import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import org.junit.jupiter.api.Test;
import org.springframework.mock.env.MockEnvironment;

/**
 * 开关被关掉这件事必须能从指标里看见：任务不在了，runs_total 变成一条不动的直线，
 * 和"指标没装"无法区分，看板上没人能判断自动出口还在不在。
 */
class RefundQueryMetricsTest {

    private double enabledValue(SimpleMeterRegistry registry) {
        return registry.get("yichen_payment_refund_query_enabled").gauge().value();
    }

    @Test
    void should_report_one_when_enabled_by_default() {
        MockEnvironment environment = new MockEnvironment();
        SimpleMeterRegistry registry = new SimpleMeterRegistry();

        // 构造时就刷一次：不等第一轮定时，避免服务刚起来时看板上是个来路不明的 0
        new RefundQueryMetrics(environment, registry);

        assertThat(enabledValue(registry)).isEqualTo(1d);
    }

    @Test
    void should_report_zero_after_switch_turned_off() {
        MockEnvironment environment = new MockEnvironment();
        SimpleMeterRegistry registry = new SimpleMeterRegistry();
        RefundQueryMetrics metrics = new RefundQueryMetrics(environment, registry);

        environment.setProperty("yichen.payment.refund.query.enabled", "false");
        metrics.refresh();

        assertThat(enabledValue(registry)).isZero();

        environment.setProperty("yichen.payment.refund.query.enabled", "true");
        metrics.refresh();

        assertThat(enabledValue(registry)).isEqualTo(1d);
    }
}
