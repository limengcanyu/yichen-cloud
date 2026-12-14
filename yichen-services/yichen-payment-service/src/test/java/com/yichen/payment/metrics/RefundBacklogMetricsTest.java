package com.yichen.payment.metrics;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import com.yichen.payment.service.RefundPersistService;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import org.junit.jupiter.api.Test;

/**
 * 退款悬单指标：正常刷新取值；刷新失败保留旧值。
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
    void should_keep_last_value_when_refresh_fails() {
        when(persistService.countUnsettled()).thenReturn(3L);
        metrics.refresh();

        when(persistService.countUnsettled()).thenThrow(new IllegalStateException("db down"));
        metrics.refresh();

        assertThat(registry.get("yichen_payment_refund_unsettled").gauge().value())
                .isEqualTo(3.0);
    }
}
