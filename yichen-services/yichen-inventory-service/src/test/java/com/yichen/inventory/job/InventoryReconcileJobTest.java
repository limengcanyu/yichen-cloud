package com.yichen.inventory.job;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.lenient;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.client.OrderInternalClient;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.api.Result;
import com.yichen.inventory.dto.ReconcileResult;
import com.yichen.inventory.entity.InventoryLogEntity;
import com.yichen.inventory.service.InventoryService;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import java.time.LocalDateTime;
import java.util.List;
import java.util.Optional;
import java.util.stream.LongStream;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

/**
 * 库存对账：只有"订单服务明确说没有"才回补，查不到一律跳过；
 * 水位只在连续成功时推进，失败的那条下轮必须还能被扫到。
 */
class InventoryReconcileJobTest {

    private static final String CURSOR_KEY = "yichen:inventory:reconcile:cursor";

    private final InventoryService inventoryService = mock(InventoryService.class);
    private final OrderInternalClient orderClient = mock(OrderInternalClient.class);
    private final RedisCacheHelper cacheHelper = mock(RedisCacheHelper.class);
    private final SimpleMeterRegistry registry = new SimpleMeterRegistry();

    private final InventoryReconcileJob job =
            new InventoryReconcileJob(inventoryService, orderClient, cacheHelper, registry);

    @BeforeEach
    void setUp() {
        lenient().when(cacheHelper.get(CURSOR_KEY, Long.class)).thenReturn(Optional.empty());
    }

    @Test
    void should_reconcile_when_order_missing() {
        when(inventoryService.findOrphanDeductCandidates(anyInt(), anyLong(), anyInt()))
                .thenReturn(List.of(flow(1L, "OD1", 3)));
        when(orderClient.exists("OD1")).thenReturn(Result.ok(false));
        when(inventoryService.reconcileOrphan("OD1", 1001L, 3)).thenReturn(true);

        ReconcileResult result = job.reconcile();

        verify(inventoryService).reconcileOrphan("OD1", 1001L, 3);
        assertThat(result.reconciled()).isEqualTo(1);
        verify(cacheHelper).set(eq(CURSOR_KEY), eq(1L), any());
    }

    @Test
    void should_leave_order_alone_when_it_exists() {
        when(inventoryService.findOrphanDeductCandidates(anyInt(), anyLong(), anyInt()))
                .thenReturn(List.of(flow(1L, "OD2", 1)));
        when(orderClient.exists("OD2")).thenReturn(Result.ok(true));

        ReconcileResult result = job.reconcile();

        verify(inventoryService, never()).reconcileOrphan(anyString(), any(), anyInt());
        assertThat(result.reconciled()).isZero();
    }

    /** 订单服务不可用时返回 data=null。这时不能当成"不存在"，否则会把真实订单的库存加回去 */
    @Test
    void should_skip_and_hold_cursor_when_order_service_unknown() {
        when(inventoryService.findOrphanDeductCandidates(anyInt(), anyLong(), anyInt()))
                .thenReturn(List.of(flow(1L, "OD3", 1)));

        ReconcileResult result = job.reconcile();

        verify(inventoryService, never()).reconcileOrphan(anyString(), any(), anyInt());
        assertThat(result.skipped()).isEqualTo(1);
        verify(cacheHelper, never()).set(anyString(), any(), any());
    }

    /** 一条失败不能挡住建功的推进：前面成功的水位照样存下来 */
    @Test
    void should_advance_cursor_only_to_last_continuous_success() {
        when(inventoryService.findOrphanDeductCandidates(anyInt(), anyLong(), anyInt()))
                .thenReturn(List.of(flow(1L, "ODA", 1), flow(2L, "ODB", 1), flow(3L, "ODC", 1)));
        when(orderClient.exists("ODA")).thenReturn(Result.ok(true));
        when(orderClient.exists("ODB")).thenReturn(Result.ok(null));
        when(orderClient.exists("ODC")).thenReturn(Result.ok(true));

        job.reconcile();

        verify(cacheHelper).set(eq(CURSOR_KEY), eq(1L), any());
    }

    /** 第二轮必须从上轮水位继续，不能又从 0 开始——否则尾部孤儿永远扫不到 */
    @Test
    void should_resume_from_saved_cursor() {
        when(cacheHelper.get(CURSOR_KEY, Long.class)).thenReturn(Optional.of(1250L));
        when(inventoryService.findOrphanDeductCandidates(anyInt(), anyLong(), anyInt()))
                .thenReturn(List.of(flow(1251L, "ODR", 1)));
        when(orderClient.exists("ODR")).thenReturn(Result.ok(false));
        when(inventoryService.reconcileOrphan("ODR", 1001L, 1)).thenReturn(true);

        job.reconcile();

        verify(inventoryService).findOrphanDeductCandidates(anyInt(), eq(1250L), anyInt());
        verify(cacheHelper).set(eq(CURSOR_KEY), eq(1251L), any());
    }

    /** 超过 6 小时仍查不到订单（订单服务长期不可用）允许放弃并推进，避免水位永久卡死 */
    @Test
    void should_abandon_stale_flow_to_unblock_cursor() {
        InventoryLogEntity stale = flow(7L, "ODSTALE", 1);
        stale.setCreateTime(LocalDateTime.now().minusHours(8));
        when(inventoryService.findOrphanDeductCandidates(anyInt(), anyLong(), anyInt()))
                .thenReturn(List.of(stale));

        job.reconcile();

        verify(inventoryService, never()).reconcileOrphan(anyString(), any(), anyInt());
        verify(cacheHelper).set(eq(CURSOR_KEY), eq(7L), any());
    }

    /** Feign 抛异常（熔断/超时）同理：跳过，下一轮再问 */
    @Test
    void should_skip_when_client_throws() {
        when(inventoryService.findOrphanDeductCandidates(anyInt(), anyLong(), anyInt()))
                .thenReturn(List.of(flow(1L, "OD4", 1)));
        when(orderClient.exists("OD4")).thenThrow(new IllegalStateException("order down"));

        ReconcileResult result = job.reconcile();

        verify(inventoryService, never()).reconcileOrphan(anyString(), any(), anyInt());
        assertThat(result.skipped()).isEqualTo(1);
    }

    /** 已经回补过（唯一索引拦下）时返回 false，不重复计数 */
    @Test
    void should_not_count_when_already_reconciled() {
        when(inventoryService.findOrphanDeductCandidates(anyInt(), anyLong(), anyInt()))
                .thenReturn(List.of(flow(1L, "OD5", 1)));
        when(orderClient.exists("OD5")).thenReturn(Result.ok(false));
        when(inventoryService.reconcileOrphan("OD5", 1001L, 1)).thenReturn(false);

        ReconcileResult result = job.reconcile();

        assertThat(result.reconciled()).isZero();
    }

    /** 满批 50 条必须继续翻页，否则积压的孤儿每轮只能清 50 条 */
    @Test
    void should_continue_to_next_batch_when_full() {
        when(inventoryService.findOrphanDeductCandidates(anyInt(), eq(0L), anyInt()))
                .thenReturn(flows(1, 50));
        when(inventoryService.findOrphanDeductCandidates(anyInt(), eq(50L), anyInt()))
                .thenReturn(flows(51, 10));
        when(orderClient.exists(anyString())).thenReturn(Result.ok(true));

        job.reconcile();

        verify(inventoryService).findOrphanDeductCandidates(anyInt(), eq(50L), anyInt());
        verify(orderClient, times(60)).exists(anyString());
    }

    private InventoryLogEntity flow(long id, String orderNo, int qty) {
        InventoryLogEntity e = new InventoryLogEntity();
        e.setId(id);
        e.setOrderNo(orderNo);
        e.setProductId(1001L);
        e.setQuantity(qty);
        e.setType("DEDUCT");
        return e;
    }

    private List<InventoryLogEntity> flows(long fromId, int count) {
        return LongStream.range(fromId, fromId + count)
                .mapToObj(id -> flow(id, "OD" + id, 1))
                .toList();
    }

    @Test
    void should_count_a_run_even_when_nothing_to_reconcile() {
        // 空轮也必须计数：这正是"任务在跑"和"任务没启用"唯一可区分的地方
        when(inventoryService.findOrphanDeductCandidates(anyInt(), anyLong(), anyInt()))
                .thenReturn(List.of());

        ReconcileResult result = job.reconcile();

        assertThat(result.scanned()).isZero();
        assertThat(registry.get("yichen_inventory_reconcile_runs_total")
                        .counter()
                        .count())
                .isEqualTo(1.0);
        assertThat(registry.get("yichen_inventory_reconcile_scanned_total")
                        .counter()
                        .count())
                .isZero();
    }

    @Test
    void should_accumulate_runs_and_reconciled_across_rounds() {
        when(inventoryService.findOrphanDeductCandidates(anyInt(), anyLong(), anyInt()))
                .thenReturn(List.of(flow(1L, "OD1", 3)));
        when(orderClient.exists("OD1")).thenReturn(Result.ok(false));
        when(inventoryService.reconcileOrphan("OD1", 1001L, 3)).thenReturn(true);

        job.reconcile();
        job.reconcile();

        assertThat(registry.get("yichen_inventory_reconcile_runs_total")
                        .counter()
                        .count())
                .isEqualTo(2.0);
        assertThat(registry.get("yichen_inventory_reconcile_reconciled_total")
                        .counter()
                        .count())
                .isEqualTo(2.0);
        assertThat(registry.get("yichen_inventory_reconcile_scanned_total")
                        .counter()
                        .count())
                .isEqualTo(2.0);
    }
}
