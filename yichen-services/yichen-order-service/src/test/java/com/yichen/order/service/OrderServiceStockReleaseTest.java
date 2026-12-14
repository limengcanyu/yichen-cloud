package com.yichen.order.service;

import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.client.InventoryClient;
import com.yichen.api.client.PaymentClient;
import com.yichen.api.client.ProductClient;
import com.yichen.api.client.RefundClient;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.mapper.OrderMapper;
import com.yichen.order.support.OrderCreateBudget;
import com.yichen.order.support.OrderEventDispatcher;
import org.junit.jupiter.api.Test;

/**
 * 库存回补毒单的人工重开：只有"已取消 + 没补上"的能重开，已补上的拒绝（否则会多补一次）。
 */
class OrderServiceStockReleaseTest {

    private final OrderMapper orderMapper = mock(OrderMapper.class);
    private final OrderPersistService persistService = mock(OrderPersistService.class);
    private final OrderStockReleaseService stockReleaseService = mock(OrderStockReleaseService.class);
    private final ProductClient productClient = mock(ProductClient.class);
    private final InventoryClient inventoryClient = mock(InventoryClient.class);
    private final PaymentClient paymentClient = mock(PaymentClient.class);
    private final RefundClient refundClient = mock(RefundClient.class);
    private final DomainEventPublisher eventPublisher = mock(DomainEventPublisher.class);
    private final RedisCacheHelper cacheHelper = mock(RedisCacheHelper.class);
    private final OrderCreateBudget createBudget = mock(OrderCreateBudget.class);
    private final OrderEventDispatcher eventDispatcher = mock(OrderEventDispatcher.class);
    private final OrderService orderService = new OrderService(
            orderMapper,
            persistService,
            stockReleaseService,
            productClient,
            inventoryClient,
            paymentClient,
            refundClient,
            eventPublisher,
            cacheHelper,
            createBudget,
            eventDispatcher);

    private OrderEntity order(String status, int stockReleased, int attempts) {
        OrderEntity order = new OrderEntity();
        order.setOrderNo("OD1");
        order.setStatus(status);
        order.setStockReleased(stockReleased);
        order.setReleaseAttempts(attempts);
        return order;
    }

    @Test
    void reopensStuckReleaseOrder() {
        when(persistService.requireByOrderNo("OD1")).thenReturn(order("CANCELLED", 0, 5));
        when(persistService.reopenStockRelease("OD1")).thenReturn(true);

        orderService.reopenStockRelease("OD1");

        verify(persistService).reopenStockRelease("OD1");
    }

    /** 已回补的单重开，下一轮会再补一次库存——唯一键能兜住，但状态本身就不该被打回去 */
    @Test
    void refusesWhenStockAlreadyReleased() {
        when(persistService.requireByOrderNo("OD1")).thenReturn(order("CANCELLED", 1, 5));

        assertThatThrownBy(() -> orderService.reopenStockRelease("OD1"))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("已回补");

        verify(persistService, never()).reopenStockRelease(anyString());
    }

    @Test
    void refusesWhenOrderNotCancelled() {
        when(persistService.requireByOrderNo("OD1")).thenReturn(order("PAID", 0, 5));

        assertThatThrownBy(() -> orderService.reopenStockRelease("OD1"))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("已取消");

        verify(persistService, never()).reopenStockRelease(anyString());
    }

    /** 条件更新失败（并发下别人先把它补上了）：不能假装成功 */
    @Test
    void failsWhenStateChangedConcurrently() {
        when(persistService.requireByOrderNo("OD1")).thenReturn(order("CANCELLED", 0, 5));
        when(persistService.reopenStockRelease("OD1")).thenReturn(false);

        assertThatThrownBy(() -> orderService.reopenStockRelease("OD1"))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("并发修改");
    }
}
