package com.yichen.order.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.client.InventoryClient;
import com.yichen.api.dto.InventoryDeductRequest;
import com.yichen.api.dto.InventoryRollbackResponse;
import com.yichen.common.core.api.Result;
import com.yichen.order.entity.OrderItemEntity;
import java.util.List;
import org.junit.jupiter.api.Test;

/**
 * 库存回补：成功才标记已回补；失败只计数等待重试；明细缺失属于数据异常，标记处理避免死循环。
 */
class OrderStockReleaseServiceTest {

    private final OrderPersistService persistService = mock(OrderPersistService.class);
    private final InventoryClient inventoryClient = mock(InventoryClient.class);
    private final OrderStockReleaseService service = new OrderStockReleaseService(persistService, inventoryClient);

    @Test
    void should_mark_released_after_rollback_success() {
        when(persistService.itemsOf("OD1")).thenReturn(List.of(item(1001L, 2)));
        when(inventoryClient.rollback(any()))
                .thenReturn(Result.ok(new InventoryRollbackResponse("OD1", 1, 0, 0, List.of(), List.of())));

        assertThat(service.release("OD1")).isTrue();
        verify(persistService).markStockReleased("OD1");
    }

    @Test
    void should_count_attempt_when_rollback_fails() {
        when(persistService.itemsOf("OD2")).thenReturn(List.of(item(1001L, 1)));
        when(inventoryClient.rollback(any())).thenThrow(new IllegalStateException("inventory down"));

        assertThat(service.release("OD2")).isFalse();
        verify(persistService).increaseReleaseAttempts("OD2");
        verify(persistService, never()).markStockReleased(anyString());
    }

    @Test
    void should_count_attempt_when_items_missing() {
        // 明细缺失属于"无从下手"，不能算"已回补"：否则这笔单直接消失在待回补清单里
        when(persistService.itemsOf("OD3")).thenReturn(List.of());

        assertThat(service.release("OD3")).isFalse();
        verify(inventoryClient, never()).rollback(any(InventoryDeductRequest.class));
        verify(persistService).increaseReleaseAttempts("OD3");
        verify(persistService, never()).markStockReleased(anyString());
    }

    private OrderItemEntity item(Long productId, int quantity) {
        OrderItemEntity item = new OrderItemEntity();
        item.setProductId(productId);
        item.setQuantity(quantity);
        return item;
    }
}
