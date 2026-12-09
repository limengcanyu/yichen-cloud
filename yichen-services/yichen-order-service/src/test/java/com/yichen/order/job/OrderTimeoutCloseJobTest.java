package com.yichen.order.job;

import com.yichen.api.client.PaymentClient;
import com.yichen.api.dto.PaymentInfoDTO;
import com.yichen.common.core.api.Result;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.service.OrderPersistService;
import com.yichen.order.service.OrderStockReleaseService;
import org.junit.jupiter.api.Test;

import java.math.BigDecimal;
import java.time.Instant;
import java.util.List;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

/**
 * 超时关单：付了钱的不能关；真没付的才关单并回补库存；支付状态查不到时宁可不关。
 */
class OrderTimeoutCloseJobTest {

    private final OrderPersistService persistService = mock(OrderPersistService.class);
    private final PaymentClient paymentClient = mock(PaymentClient.class);
    private final OrderStockReleaseService stockReleaseService = mock(OrderStockReleaseService.class);
    private final OrderTimeoutCloseJob job =
            new OrderTimeoutCloseJob(persistService, paymentClient, stockReleaseService, 15);

    @Test
    void should_mark_paid_instead_of_closing_when_already_paid() {
        when(persistService.findTimeoutUnpaid(any(), anyInt())).thenReturn(List.of(order("OD1", "PAY1")));
        when(paymentClient.getByOrderNo("OD1")).thenReturn(Result.ok(
                new PaymentInfoDTO("PAY1", "OD1", BigDecimal.TEN, "PAID", Instant.now())));
        when(persistService.markPaid("OD1", "PAY1")).thenReturn(true);

        job.closeTimeoutOrders();

        verify(persistService).markPaid("OD1", "PAY1");
        verify(persistService, never()).markCancelled(anyString());
        verify(stockReleaseService, never()).release(anyString());
    }

    @Test
    void should_close_and_release_stock_when_still_waiting_payment() {
        when(persistService.findTimeoutUnpaid(any(), anyInt())).thenReturn(List.of(order("OD2", "PAY2")));
        when(paymentClient.getByOrderNo("OD2")).thenReturn(Result.ok(
                new PaymentInfoDTO("PAY2", "OD2", BigDecimal.TEN, "WAIT_PAY", null)));
        when(persistService.markCancelled("OD2")).thenReturn(true);

        job.closeTimeoutOrders();

        verify(persistService).markCancelled("OD2");
        verify(stockReleaseService).release("OD2");
    }

    @Test
    void should_skip_when_payment_status_unknown_for_order_with_payment_no() {
        when(persistService.findTimeoutUnpaid(any(), anyInt())).thenReturn(List.of(order("OD3", "PAY3")));
        when(paymentClient.getByOrderNo("OD3")).thenReturn(Result.ok(null));

        job.closeTimeoutOrders();

        verify(persistService, never()).markCancelled(anyString());
        verify(stockReleaseService, never()).release(anyString());
    }

    @Test
    void should_close_when_no_payment_order_was_ever_created() {
        when(persistService.findTimeoutUnpaid(any(), anyInt())).thenReturn(List.of(order("OD4", null)));
        when(persistService.markCancelled("OD4")).thenReturn(true);

        job.closeTimeoutOrders();

        verify(persistService).markCancelled("OD4");
        verify(stockReleaseService).release("OD4");
    }

    @Test
    void should_count_attempt_when_release_fails() {
        when(persistService.findTimeoutUnpaid(any(), anyInt())).thenReturn(List.of(order("OD5", null)));
        when(persistService.markCancelled("OD5")).thenReturn(true);
        when(stockReleaseService.release("OD5"))
                .thenThrow(new IllegalStateException("inventory down"));

        job.closeTimeoutOrders();

        // 回补失败不影响关单，异常被本单兜住，下一轮补偿任务再补
        verify(persistService).markCancelled("OD5");
        verify(stockReleaseService).release("OD5");
    }

    @Test
    void should_release_stock_for_cancelled_orders_in_retry_round() {
        when(persistService.findStockReleasePending(anyInt(), anyInt())).thenReturn(List.of(order("OD6", "PAY6")));

        job.retryStockRelease();

        verify(stockReleaseService).release("OD6");
    }

    private OrderEntity order(String orderNo, String paymentNo) {
        OrderEntity order = new OrderEntity();
        order.setOrderNo(orderNo);
        order.setPaymentNo(paymentNo);
        order.setStatus("PENDING_PAYMENT");
        return order;
    }
}