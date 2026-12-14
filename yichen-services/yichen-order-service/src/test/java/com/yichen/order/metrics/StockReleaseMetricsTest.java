package com.yichen.order.metrics;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import com.yichen.order.entity.OrderEntity;
import com.yichen.order.service.OrderPersistService;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import java.util.List;
import org.junit.jupiter.api.Test;

/**
 * 积压指标：值来自持久层的两个查询；刷新失败必须保留旧值，不能清成 0。
 */
class StockReleaseMetricsTest {

    private final OrderPersistService persistService = mock(OrderPersistService.class);
    private final SimpleMeterRegistry registry = new SimpleMeterRegistry();
    private final StockReleaseMetrics metrics = new StockReleaseMetrics(persistService, registry);

    @Test
    void should_expose_pending_and_stuck_counts() {
        when(persistService.findStockReleasePending(anyInt(), anyInt()))
                .thenReturn(List.of(new OrderEntity(), new OrderEntity()));
        when(persistService.findStockReleaseStuck(anyInt(), anyInt())).thenReturn(List.of(new OrderEntity()));

        metrics.refresh();

        assertThat(registry.get("yichen_order_stock_release_pending").gauge().value())
                .isEqualTo(2.0);
        assertThat(registry.get("yichen_order_stock_release_stuck").gauge().value())
                .isEqualTo(1.0);
    }

    @Test
    void should_keep_last_value_when_refresh_fails() {
        when(persistService.findStockReleasePending(anyInt(), anyInt())).thenReturn(List.of(new OrderEntity()));
        when(persistService.findStockReleaseStuck(anyInt(), anyInt())).thenReturn(List.of(new OrderEntity()));
        metrics.refresh();

        // 数据库抖动：清成 0 会让看板显示"全部处理完了"，比不刷新更糟
        when(persistService.findStockReleasePending(anyInt(), anyInt()))
                .thenThrow(new IllegalStateException("db down"));
        metrics.refresh();

        assertThat(registry.get("yichen_order_stock_release_pending").gauge().value())
                .isEqualTo(1.0);
        assertThat(registry.get("yichen_order_stock_release_stuck").gauge().value())
                .isEqualTo(1.0);
    }
}
