package com.yichen.order.job;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.client.PaymentClient;
import com.yichen.api.dto.PaymentInfoDTO;
import com.yichen.common.core.api.Result;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.mapper.OrderMapper;
import com.yichen.order.service.OrderPersistService;
import java.math.BigDecimal;
import java.util.ArrayList;
import java.util.List;
import java.util.stream.IntStream;
import org.junit.jupiter.api.Test;

/**
 * 对账补偿：支付服务说已支付、订单还停在待支付时，要补齐订单状态；其它情况不动。
 *
 * <p>另有两条与吞吐相关：单次执行要能连续补多批（否则 50 单/分钟追不上下单速度），
 * 以及必须受批次上限约束（否则积压极大时一轮跑不完，占死调度线程）。
 */
class PaymentReconcileJobTest {

    private final OrderMapper orderMapper = mock(OrderMapper.class);
    private final OrderPersistService persistService = mock(OrderPersistService.class);
    private final PaymentClient paymentClient = mock(PaymentClient.class);
    private final PaymentReconcileJob job = new PaymentReconcileJob(orderMapper, persistService, paymentClient);

    @Test
    void should_mark_paid_when_payment_already_paid() {
        when(orderMapper.selectList(any())).thenReturn(List.of(order(1L, "OD1", "PAY1")));
        when(paymentClient.getByOrderNo("OD1"))
                .thenReturn(Result.ok(new PaymentInfoDTO("PAY1", "OD1", BigDecimal.TEN, "PAID", null)));
        when(persistService.markPaid("OD1", "PAY1")).thenReturn(true);

        job.reconcilePaymentStatus();

        verify(persistService).markPaid("OD1", "PAY1");
    }

    @Test
    void should_skip_when_payment_not_paid() {
        when(orderMapper.selectList(any())).thenReturn(List.of(order(1L, "OD2", "PAY2")));
        when(paymentClient.getByOrderNo("OD2"))
                .thenReturn(Result.ok(new PaymentInfoDTO("PAY2", "OD2", BigDecimal.TEN, "WAIT_PAY", null)));

        job.reconcilePaymentStatus();

        verify(persistService, never()).markPaid(anyString(), anyString());
    }

    @Test
    void should_keep_going_when_payment_service_unavailable() {
        when(orderMapper.selectList(any())).thenReturn(List.of(order(1L, "OD3", "PAY3")));
        when(paymentClient.getByOrderNo("OD3")).thenThrow(new IllegalStateException("down"));

        job.reconcilePaymentStatus();

        verify(persistService, never()).markPaid(anyString(), anyString());
    }

    /** 第一批满 50 单、第二批只有 20 单：要两批都补，而不是只补第一批。 */
    @Test
    void should_continue_into_next_batch_when_current_batch_is_full() {
        List<OrderEntity> full = orders(1L, 50);
        List<OrderEntity> rest = orders(51L, 20);
        when(orderMapper.selectList(any())).thenReturn(full, rest);
        for (OrderEntity order : concat(full, rest)) {
            when(paymentClient.getByOrderNo(order.getOrderNo()))
                    .thenReturn(Result.ok(new PaymentInfoDTO(
                            order.getPaymentNo(), order.getOrderNo(), BigDecimal.TEN, "PAID", null)));
            when(persistService.markPaid(order.getOrderNo(), order.getPaymentNo()))
                    .thenReturn(true);
        }

        job.reconcilePaymentStatus();

        verify(orderMapper, times(2)).selectList(any());
        verify(persistService, times(70)).markPaid(anyString(), anyString());
    }

    /** 每批都满且都没支付：最多跑 10 批就停，不能无限翻页。 */
    @Test
    void should_stop_at_max_batches_even_if_backlog_remains() {
        List<OrderEntity> batch = orders(1L, 50);
        when(orderMapper.selectList(any())).thenReturn(batch);
        for (OrderEntity order : batch) {
            when(paymentClient.getByOrderNo(order.getOrderNo()))
                    .thenReturn(Result.ok(new PaymentInfoDTO(
                            order.getPaymentNo(), order.getOrderNo(), BigDecimal.TEN, "WAIT_PAY", null)));
        }

        job.reconcilePaymentStatus();

        verify(orderMapper, times(10)).selectList(any());
        verify(persistService, never()).markPaid(anyString(), anyString());
    }

    private List<OrderEntity> orders(long startId, int count) {
        return IntStream.range(0, count)
                .mapToObj(i -> order(startId + i, "OD" + (startId + i), "PAY" + (startId + i)))
                .toList();
    }

    private List<OrderEntity> concat(List<OrderEntity> a, List<OrderEntity> b) {
        List<OrderEntity> all = new ArrayList<>(a);
        all.addAll(b);
        return all;
    }

    private OrderEntity order(Long id, String orderNo, String paymentNo) {
        OrderEntity order = new OrderEntity();
        order.setId(id);
        order.setOrderNo(orderNo);
        order.setPaymentNo(paymentNo);
        order.setStatus("PENDING_PAYMENT");
        return order;
    }
}
