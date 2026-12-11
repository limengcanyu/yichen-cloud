package com.yichen.order.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.client.InventoryClient;
import com.yichen.api.client.PaymentClient;
import com.yichen.api.client.ProductClient;
import com.yichen.api.client.RefundClient;
import com.yichen.api.dto.RefundInfoDTO;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.api.Result;
import com.yichen.common.core.context.LoginUser;
import com.yichen.common.core.context.UserContext;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.entity.OrderItemEntity;
import com.yichen.order.mapper.OrderMapper;
import java.math.BigDecimal;
import java.time.Instant;
import java.util.List;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

/**
 * 订单详情里的退款视图：已关闭的订单才去问支付服务，问不到一律降级，
 * 不能让退款查询把"订单详情"本身搞挂。
 */
class OrderServiceRefundViewTest {

    private final OrderMapper orderMapper = mock(OrderMapper.class);
    private final OrderPersistService persistService = mock(OrderPersistService.class);
    private final OrderStockReleaseService stockReleaseService = mock(OrderStockReleaseService.class);
    private final ProductClient productClient = mock(ProductClient.class);
    private final InventoryClient inventoryClient = mock(InventoryClient.class);
    private final PaymentClient paymentClient = mock(PaymentClient.class);
    private final RefundClient refundClient = mock(RefundClient.class);
    private final DomainEventPublisher eventPublisher = mock(DomainEventPublisher.class);
    private final RedisCacheHelper cacheHelper = mock(RedisCacheHelper.class);
    private final OrderService orderService = new OrderService(
            orderMapper,
            persistService,
            stockReleaseService,
            productClient,
            inventoryClient,
            paymentClient,
            refundClient,
            eventPublisher,
            cacheHelper);

    @BeforeEach
    void setUp() {
        UserContext.set(new LoginUser(100L, "demo", List.of("USER")));
    }

    @AfterEach
    void tearDown() {
        UserContext.clear();
    }

    @Test
    void should_expose_refund_on_cancelled_order() {
        when(persistService.requireByOrderNo("OD1")).thenReturn(order("OD1", "CANCELLED"));
        when(persistService.itemsOf("OD1")).thenReturn(items());
        when(refundClient.getByOrderNo("OD1"))
                .thenReturn(Result.ok(new RefundInfoDTO("REF1", "OD1", "PAY1", BigDecimal.TEN, "REFUNDING", 1, null)));

        var response = orderService.detail("OD1");

        assertThat(response.refund()).isNotNull();
        assertThat(response.refund().refundNo()).isEqualTo("REF1");
        assertThat(response.refund().status()).isEqualTo("REFUNDING");
        assertThat(response.refund().attempts()).isEqualTo(1);
    }

    @Test
    void should_return_refunded_status_with_time() {
        Instant refundTime = Instant.parse("2026-12-09T02:00:00Z");
        when(persistService.requireByOrderNo("OD2")).thenReturn(order("OD2", "CANCELLED"));
        when(persistService.itemsOf("OD2")).thenReturn(items());
        when(refundClient.getByOrderNo("OD2"))
                .thenReturn(
                        Result.ok(new RefundInfoDTO("REF2", "OD2", "PAY2", BigDecimal.TEN, "REFUNDED", 1, refundTime)));

        var response = orderService.detail("OD2");

        assertThat(response.refund().status()).isEqualTo("REFUNDED");
        assertThat(response.refund().refundTime()).isEqualTo(refundTime);
    }

    @Test
    void should_not_call_refund_service_for_unclosed_order() {
        when(persistService.requireByOrderNo("OD3")).thenReturn(order("OD3", "PENDING_PAYMENT"));
        when(persistService.itemsOf("OD3")).thenReturn(items());

        var response = orderService.detail("OD3");

        assertThat(response.refund()).isNull();
        // 待支付的单不可能有退款，多一次远程调用纯属浪费
        verify(refundClient, never()).getByOrderNo(anyString());
    }

    @Test
    void should_query_refund_for_paid_order_but_tolerate_absence() {
        when(persistService.requireByOrderNo("OD9")).thenReturn(order("OD9", "PAID"));
        when(persistService.itemsOf("OD9")).thenReturn(items());
        when(refundClient.getByOrderNo("OD9")).thenReturn(Result.ok(null));

        var response = orderService.detail("OD9");

        assertThat(response.status()).isEqualTo("PAID");
        assertThat(response.refund()).isNull();
        // 已支付订单可能是售后/客服退款，必须问一次
        verify(refundClient, times(1)).getByOrderNo("OD9");
    }

    @Test
    void should_degrade_when_refund_service_unavailable() {
        when(persistService.requireByOrderNo("OD4")).thenReturn(order("OD4", "CANCELLED"));
        when(persistService.itemsOf("OD4")).thenReturn(items());
        when(refundClient.getByOrderNo("OD4")).thenThrow(new RuntimeException("feign: refund service unavailable"));

        var response = orderService.detail("OD4");

        // 退款查不到只是少一块展示，订单本身必须照常返回
        assertThat(response.orderNo()).isEqualTo("OD4");
        assertThat(response.status()).isEqualTo("CANCELLED");
        assertThat(response.refund()).isNull();
        assertThat(response.items()).hasSize(1);
    }

    @Test
    void should_degrade_when_refund_absent() {
        when(persistService.requireByOrderNo("OD5")).thenReturn(order("OD5", "CANCELLED"));
        when(persistService.itemsOf("OD5")).thenReturn(items());
        when(refundClient.getByOrderNo("OD5")).thenReturn(Result.ok(null));

        var response = orderService.detail("OD5");

        assertThat(response.refund()).isNull();
    }

    @Test
    void should_not_query_refund_for_each_order_in_list() {
        when(persistService.itemsOf(anyString())).thenReturn(items());

        var page = new com.baomidou.mybatisplus.extension.plugins.pagination.Page<OrderEntity>(1, 10);
        page.setRecords(List.of(order("OD6", "CANCELLED"), order("OD7", "CANCELLED")));
        page.setTotal(2);
        when(orderMapper.selectPage(org.mockito.ArgumentMatchers.any(), org.mockito.ArgumentMatchers.any()))
                .thenReturn(page);

        var result = orderService.myOrders(com.yichen.common.core.api.PageQuery.of(1, 10));

        assertThat(result.records()).hasSize(2);
        assertThat(result.records()).allSatisfy(r -> assertThat(r.refund()).isNull());
        verify(refundClient, never()).getByOrderNo(anyString());
    }

    /**
     * 全额退款后订单表里仍然是 PAID（钱退出去了、状态没变），这里必须给出 REFUNDED，
     * 否则用户看到的还是"已支付"，以为钱没退。
     */
    @Test
    void should_show_refunded_settlement_when_full_amount_refunded() {
        when(persistService.requireByOrderNo("OD10")).thenReturn(order("OD10", "PAID"));
        when(persistService.itemsOf("OD10")).thenReturn(items());
        when(refundClient.getByOrderNo("OD10"))
                .thenReturn(Result.ok(new RefundInfoDTO("REF10", "OD10", "PAY1", BigDecimal.TEN, "REFUNDED", 1, null)));

        var response = orderService.detail("OD10");

        assertThat(response.status()).isEqualTo("PAID");
        assertThat(response.settlementStatus()).isEqualTo("REFUNDED");
    }

    @Test
    void should_show_partially_refunded_when_amount_less_than_order_total() {
        when(persistService.requireByOrderNo("OD11")).thenReturn(order("OD11", "PAID"));
        when(persistService.itemsOf("OD11")).thenReturn(items());
        when(refundClient.getByOrderNo("OD11"))
                .thenReturn(Result.ok(
                        new RefundInfoDTO("REF11", "OD11", "PAY1", new BigDecimal("5.00"), "REFUNDED", 1, null)));

        var response = orderService.detail("OD11");

        assertThat(response.settlementStatus()).isEqualTo("PARTIALLY_REFUNDED");
    }

    /** 退款单还在执行中，钱没出去，不能提前说"已退款"。 */
    @Test
    void should_keep_paid_settlement_while_refund_in_progress() {
        when(persistService.requireByOrderNo("OD12")).thenReturn(order("OD12", "PAID"));
        when(persistService.itemsOf("OD12")).thenReturn(items());
        when(refundClient.getByOrderNo("OD12"))
                .thenReturn(
                        Result.ok(new RefundInfoDTO("REF12", "OD12", "PAY1", BigDecimal.TEN, "REFUNDING", 1, null)));

        var response = orderService.detail("OD12");

        assertThat(response.settlementStatus()).isEqualTo("PAID");
    }

    @Test
    void should_map_plain_states_to_settlement_view() {
        when(persistService.itemsOf("OD13")).thenReturn(items());
        when(persistService.itemsOf("OD14")).thenReturn(items());
        when(persistService.requireByOrderNo("OD13")).thenReturn(order("OD13", "CANCELLED"));
        when(persistService.requireByOrderNo("OD14")).thenReturn(order("OD14", "PENDING_PAYMENT"));
        when(refundClient.getByOrderNo("OD13")).thenReturn(Result.ok(null));

        assertThat(orderService.detail("OD13").settlementStatus()).isEqualTo("CLOSED");
        assertThat(orderService.detail("OD14").settlementStatus()).isEqualTo("UNPAID");
    }

    @Test
    void should_reject_other_users_order_before_querying_refund() {
        when(persistService.requireByOrderNo("OD8")).thenReturn(order("OD8", "CANCELLED", 999L));

        org.assertj.core.api.Assertions.assertThatThrownBy(() -> orderService.detail("OD8"))
                .isInstanceOf(com.yichen.common.core.exception.BizException.class);

        verify(refundClient, times(0)).getByOrderNo(anyString());
        verify(persistService, never()).itemsOf(anyString());
    }

    private OrderEntity order(String orderNo, String status) {
        return order(orderNo, status, 100L);
    }

    private OrderEntity order(String orderNo, String status, Long userId) {
        OrderEntity order = new OrderEntity();
        order.setOrderNo(orderNo);
        order.setUserId(userId);
        order.setStatus(status);
        order.setTotalAmount(BigDecimal.TEN);
        order.setPaymentNo("PAY1");
        return order;
    }

    private List<OrderItemEntity> items() {
        OrderItemEntity item = new OrderItemEntity();
        item.setOrderNo("OD1");
        item.setProductId(1001L);
        item.setProductName("机械键盘");
        item.setPrice(BigDecimal.TEN);
        item.setQuantity(1);
        return List.of(item);
    }
}
