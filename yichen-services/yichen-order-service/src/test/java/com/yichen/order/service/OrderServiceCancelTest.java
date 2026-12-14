package com.yichen.order.service;

import static org.assertj.core.api.Assertions.assertThat;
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
import com.yichen.common.core.context.LoginUser;
import com.yichen.common.core.context.UserContext;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.mapper.OrderMapper;
import com.yichen.order.support.OrderCreateBudget;
import com.yichen.order.support.OrderEventDispatcher;
import java.math.BigDecimal;
import java.util.List;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

/**
 * 用户取消订单：只能取消自己的、已支付的不能取消、重复取消幂等，且只有真正关单成功才回补库存。
 */
class OrderServiceCancelTest {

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

    @BeforeEach
    void setUp() {
        UserContext.set(new LoginUser(100L, "demo", List.of("USER")));
    }

    @AfterEach
    void tearDown() {
        UserContext.clear();
    }

    @Test
    void should_cancel_and_release_stock() {
        when(persistService.requireByOrderNo("OD1"))
                .thenReturn(order("OD1", 100L, "PENDING_PAYMENT"))
                .thenReturn(order("OD1", 100L, "CANCELLED"));
        when(persistService.markCancelled("OD1")).thenReturn(true);
        when(persistService.itemsOf("OD1")).thenReturn(List.of());

        var response = orderService.cancel("OD1");

        assertThat(response.status()).isEqualTo("CANCELLED");
        verify(stockReleaseService).release("OD1");
    }

    @Test
    void should_reject_when_already_paid() {
        when(persistService.requireByOrderNo("OD2")).thenReturn(order("OD2", 100L, "PAID"));

        assertThatThrownBy(() -> orderService.cancel("OD2"))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.ORDER_STATUS_INVALID.getCode());
        verify(stockReleaseService, never()).release(anyString());
    }

    @Test
    void should_reject_other_users_order() {
        when(persistService.requireByOrderNo("OD3")).thenReturn(order("OD3", 999L, "PENDING_PAYMENT"));

        assertThatThrownBy(() -> orderService.cancel("OD3"))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.FORBIDDEN.getCode());
        verify(persistService, never()).markCancelled(anyString());
    }

    @Test
    void should_be_idempotent_when_already_cancelled() {
        when(persistService.requireByOrderNo("OD4")).thenReturn(order("OD4", 100L, "CANCELLED"));

        var response = orderService.cancel("OD4");

        assertThat(response.status()).isEqualTo("CANCELLED");
        verify(persistService, never()).markCancelled(anyString());
        verify(stockReleaseService, never()).release(anyString());
    }

    @Test
    void should_reject_when_concurrent_payment_won_the_race() {
        // 条件更新 0 行：这一瞬间支付事件先落地，订单已不是待支付
        when(persistService.requireByOrderNo("OD5")).thenReturn(order("OD5", 100L, "PENDING_PAYMENT"));
        when(persistService.markCancelled("OD5")).thenReturn(false);

        assertThatThrownBy(() -> orderService.cancel("OD5"))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.ORDER_STATUS_INVALID.getCode());
        verify(stockReleaseService, never()).release(anyString());
    }

    private OrderEntity order(String orderNo, Long userId, String status) {
        OrderEntity order = new OrderEntity();
        order.setOrderNo(orderNo);
        order.setUserId(userId);
        order.setStatus(status);
        order.setTotalAmount(BigDecimal.TEN);
        return order;
    }
}
