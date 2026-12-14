package com.yichen.payment.metrics;

import com.yichen.payment.service.RefundPersistService;
import io.micrometer.core.instrument.Gauge;
import io.micrometer.core.instrument.MeterRegistry;
import java.util.concurrent.atomic.AtomicInteger;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * 退款悬单指标：{@code UNKNOWN}（渠道超时、不知钱退没退）+ {@code FAILED}（重试到顶转人工）。
 *
 * <p>第六十六轮把这个数做成了清单接口，第六十七轮给了 reopen。但清单要人去拉，
 * 这里暴露成指标，规则里"持续 30 分钟还有悬单"才有人被叫醒。
 */
@Component
public class RefundBacklogMetrics {

    private static final Logger log = LoggerFactory.getLogger(RefundBacklogMetrics.class);

    private final RefundPersistService persistService;
    private final AtomicInteger unsettled = new AtomicInteger();

    public RefundBacklogMetrics(RefundPersistService persistService, MeterRegistry registry) {
        this.persistService = persistService;
        Gauge.builder("yichen_payment_refund_unsettled", unsettled, AtomicInteger::get)
                .description("悬着的退款单数（UNKNOWN + FAILED），需要人工定性或重开")
                .register(registry);
    }

    @Scheduled(
            initialDelayString = "${yichen.payment.refund.metrics-initial-delay:20s}",
            fixedDelayString = "${yichen.payment.refund.metrics-interval:30s}")
    public void refresh() {
        try {
            unsettled.set((int) persistService.countUnsettled());
        } catch (RuntimeException ex) {
            // 同订单侧：刷新失败保留旧值，不要伪装成 0
            log.warn("退款悬单指标刷新失败，保留上一次的值 unsettled={}", unsettled.get(), ex);
        }
    }
}
