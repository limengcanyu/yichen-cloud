package com.yichen.payment.metrics;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import com.yichen.payment.service.RefundPersistService;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import org.junit.jupiter.api.Test;

/**
 * 退款积压指标：悬单（UNKNOWN+FAILED）和"还在重试队列里"（REQUIRED+REFUNDING）各自刷新；
 * 刷新失败两个都保留旧值。
 */
class RefundBacklogMetricsTest {

    private final RefundPersistService persistService = mock(RefundPersistService.class);
    private final SimpleMeterRegistry registry = new SimpleMeterRegistry();
    private final RefundBacklogMetrics metrics = new RefundBacklogMetrics(persistService, registry);

    @Test
    void should_expose_unsettled_count() {
        when(persistService.countUnsettled()).thenReturn(3L);

        metrics.refresh();

        assertThat(registry.get("yichen_payment_refund_unsettled").gauge().value())
                .isEqualTo(3.0);
    }

    @Test
    void should_expose_inflight_count_apart_from_unsettled() {
        // 两半是互斥的：还在自动重试队列里的单不算悬单，否则"补上 inflight"只是同一个数算了两遍
        when(persistService.countUnsettled()).thenReturn(0L);
        when(persistService.countInflight()).thenReturn(2L);

        metrics.refresh();

        assertThat(registry.get("yichen_payment_refund_inflight").gauge().value())
                .isEqualTo(2.0);
        assertThat(registry.get("yichen_payment_refund_unsettled").gauge().value())
                .isEqualTo(0.0);
    }

    @Test
    void should_keep_last_value_when_refresh_fails() {
        when(persistService.countUnsettled()).thenReturn(3L);
        when(persistService.countInflight()).thenReturn(1L);
        metrics.refresh();

        when(persistService.countUnsettled()).thenThrow(new IllegalStateException("db down"));
        metrics.refresh();

        assertThat(registry.get("yichen_payment_refund_unsettled").gauge().value())
                .isEqualTo(3.0);
        assertThat(registry.get("yichen_payment_refund_inflight").gauge().value())
                .isEqualTo(1.0);
    }
}
