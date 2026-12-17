package com.yichen.payment.metrics;

import io.micrometer.core.instrument.Gauge;
import io.micrometer.core.instrument.MeterRegistry;
import java.util.concurrent.atomic.AtomicInteger;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.core.env.Environment;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * 退款自动查单"在不在跑"的指标。
 *
 * <p>为什么不能只看 {@code runs_total}：任务被 {@code enabled=false} 关掉之后，runs 就是一条
 * 不动的直线，而"指标不动"和"这个指标压根没有"在看板上长得一模一样。付款侧的暂停状态是靠
 * {@code QueryJobGate} 的 paused 指标暴露的，《verify-query-job-gate-metrics》就是为了
 * "暂停能被看见"。退款侧没有运行期闸门（它是一个配置开关），所以这里直接把配置值报上来——
 * 否则有人排查时把开关关掉、忘了开回来，{@code UNKNOWN} 就又回到"只能人工"的原始状态，
 * 而且没人知道。
 *
 * <p>本组件**不受** {@code yichen.payment.refund.query.enabled} 约束：正是因为它要报告这个开关被关掉。
 */
@Component
public class RefundQueryMetrics {

    private static final Logger log = LoggerFactory.getLogger(RefundQueryMetrics.class);

    private final Environment environment;
    private final AtomicInteger enabled = new AtomicInteger(1);

    public RefundQueryMetrics(Environment environment, MeterRegistry registry) {
        this.environment = environment;
        Gauge.builder("yichen_payment_refund_query_enabled", enabled, AtomicInteger::get)
                .description("退款自动查单是否启用（0=关掉了，UNKNOWN 退回只能人工）")
                .register(registry);
        // 构造时就刷一次：服务刚起来、第一轮定时还没触发时，看板上不能出现一个来路不明的 0
        refresh();
    }

    @Scheduled(
            initialDelayString = "${yichen.payment.refund.query.metrics-initial-delay:20s}",
            fixedDelayString = "${yichen.payment.refund.query.metrics-interval:30s}")
    public void refresh() {
        boolean on = environment.getProperty("yichen.payment.refund.query.enabled", Boolean.class, true);
        int next = on ? 1 : 0;
        if (enabled.getAndSet(next) != next) {
            log.warn("退款自动查单开关变为 {}（0=关闭）", next);
        }
    }
}
