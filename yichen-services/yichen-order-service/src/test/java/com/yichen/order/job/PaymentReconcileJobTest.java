package com.yichen.order.job;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.client.PaymentClient;
import com.yichen.api.dto.PaymentInfoDTO;
import com.yichen.common.core.api.Result;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.mapper.OrderMapper;
import com.yichen.order.service.OrderPersistService;
import java.math.BigDecimal;
import java.util.List;
import org.junit.jupiter.api.Test;

/**
 * 对账补偿：支付服务说已支付、订单还停在待支付时，要补齐订单状态；其它情况不动。
 */
class PaymentReconcileJobTest {

    private final OrderMapper orderMapper = mock(OrderMapper.class);
    private final OrderPersistService persistService = mock(OrderPersistService.class);
    private final PaymentClient paymentClient = mock(PaymentClient.class);
    private final PaymentReconcileJob job = new PaymentReconcileJob(orderMapper, persistService, paymentClient);

    @Test
    void should_mark_paid_when_payment_already_paid() {
        when(orderMapper.selectList(any())).thenReturn(List.of(order("OD1", "PAY1")));
        when(paymentClient.getByOrderNo("OD1"))
                .thenReturn(Result.ok(new PaymentInfoDTO("PAY1", "OD1", BigDecimal.TEN, "PAID", null)));
        when(persistService.markPaid("OD1", "PAY1")).thenReturn(true);

        job.reconcilePaymentStatus();

        verify(persistService).markPaid("OD1", "PAY1");
    }

    @Test
    void should_skip_when_payment_not_paid() {
        when(orderMapper.selectList(any())).thenReturn(List.of(order("OD2", "PAY2")));
        when(paymentClient.getByOrderNo("OD2"))
                .thenReturn(Result.ok(new PaymentInfoDTO("PAY2", "OD2", BigDecimal.TEN, "WAIT_PAY", null)));

        job.reconcilePaymentStatus();

        verify(persistService, never()).markPaid(anyString(), anyString());
    }

    @Test
    void should_keep_going_when_payment_service_unavailable() {
        when(orderMapper.selectList(any())).thenReturn(List.of(order("OD3", "PAY3")));
        when(paymentClient.getByOrderNo("OD3")).thenThrow(new IllegalStateException("down"));

        job.reconcilePaymentStatus();

        verify(persistService, never()).markPaid(anyString(), anyString());
    }

    private OrderEntity order(String orderNo, String paymentNo) {
        OrderEntity order = new OrderEntity();
        order.setOrderNo(orderNo);
        order.setPaymentNo(paymentNo);
        order.setStatus("PENDING_PAYMENT");
        return order;
    }
}
