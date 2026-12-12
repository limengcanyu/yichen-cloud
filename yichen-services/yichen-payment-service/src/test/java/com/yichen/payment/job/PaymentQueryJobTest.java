package com.yichen.payment.job;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.ArgumentMatchers.isNull;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.payment.callback.PaymentCallbackAck;
import com.yichen.payment.channel.ChannelQueryGateway;
import com.yichen.payment.channel.ChannelTradeResult;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.service.PaymentPersistService;
import com.yichen.payment.service.PaymentService;
import java.math.BigDecimal;
import java.util.List;
import java.util.Optional;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.test.util.ReflectionTestUtils;

/**
 * 主动查单：渠道没付就什么都不做；金额不一致宁可不动；单笔异常不影响整批。
 */
class PaymentQueryJobTest {

    private static final java.time.LocalDateTime LAST_CREATE_TIME = java.time.LocalDateTime.of(2026, 12, 12, 10, 0, 0);

    private final PaymentPersistService persistService = mock(PaymentPersistService.class);
    private final PaymentService paymentService = mock(PaymentService.class);
    private final ChannelQueryGateway queryGateway = mock(ChannelQueryGateway.class);
    private final PaymentQueryJob job = new PaymentQueryJob(persistService, paymentService, queryGateway);

    @BeforeEach
    void setUp() {
        ReflectionTestUtils.setField(job, "staleMinutes", 2L);
        ReflectionTestUtils.setField(job, "maxAgeMinutes", 30L);
        ReflectionTestUtils.setField(job, "batchSize", 50);
        ReflectionTestUtils.setField(job, "maxBatches", 10);
        ReflectionTestUtils.setField(job, "maxDurationMillis", 20_000L);
        ReflectionTestUtils.setField(job, "defaultChannel", "mock");
    }

    private PaymentEntity payment(String paymentNo) {
        PaymentEntity payment = new PaymentEntity();
        payment.setPaymentNo(paymentNo);
        payment.setOrderNo("OD-" + paymentNo);
        payment.setAmount(new BigDecimal("399.00"));
        payment.setStatus("WAIT_PAY");
        return payment;
    }

    private ChannelTradeResult trade(String amount) {
        return new ChannelTradeResult("TRADE-" + amount, new BigDecimal(amount), true);
    }

    @Test
    void skipsWhenNoStalePayment() {
        when(persistService.findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt()))
                .thenReturn(List.of());

        job.queryWaitingPayments();

        verify(queryGateway, never()).queryPaid(anyString());
    }

    @Test
    void skipsWhenChannelSaysUnpaid() {
        when(persistService.findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt()))
                .thenReturn(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.empty());

        job.queryWaitingPayments();

        verify(paymentService, never()).applyChannelPaid(anyString(), anyString(), anyString(), any());
    }

    @Test
    void appliesWhenChannelPaidAndAmountMatches() {
        when(persistService.findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt()))
                .thenReturn(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.of(trade("399.00")));
        when(paymentService.applyChannelPaid(eq("mock"), eq("PAY-1"), eq("TRADE-399.00"), any()))
                .thenReturn(new PaymentCallbackAck("PAY-1", "OD-PAY-1", new BigDecimal("399.00"), "PAID", true, false));

        job.queryWaitingPayments();

        verify(paymentService).applyChannelPaid("mock", "PAY-1", "TRADE-399.00", new BigDecimal("399.00"));
    }

    @Test
    void refusesWhenAmountDiffers() {
        when(persistService.findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt()))
                .thenReturn(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.of(trade("0.01")));

        job.queryWaitingPayments();

        verify(paymentService, never()).applyChannelPaid(anyString(), anyString(), anyString(), any());
    }

    @Test
    void continuesBatchWhenOnePaymentFails() {
        when(persistService.findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt()))
                .thenReturn(List.of(payment("PAY-1"), payment("PAY-2")));
        when(queryGateway.queryPaid("PAY-1")).thenThrow(new IllegalStateException("渠道超时"));
        when(queryGateway.queryPaid("PAY-2")).thenReturn(Optional.of(trade("399.00")));
        when(paymentService.applyChannelPaid(anyString(), eq("PAY-2"), anyString(), any()))
                .thenReturn(new PaymentCallbackAck("PAY-2", "OD-PAY-2", new BigDecimal("399.00"), "PAID", true, false));

        job.queryWaitingPayments();

        verify(paymentService).applyChannelPaid(anyString(), eq("PAY-2"), anyString(), any());
    }

    @Test
    void doesNotCountDuplicatedAsFix() {
        when(persistService.findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt()))
                .thenReturn(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.of(trade("399.00")));
        when(paymentService.applyChannelPaid(anyString(), anyString(), anyString(), any()))
                .thenReturn(new PaymentCallbackAck("PAY-1", "OD-PAY-1", new BigDecimal("399.00"), "PAID", true, true));

        job.queryWaitingPayments();

        verify(paymentService).applyChannelPaid(anyString(), anyString(), anyString(), any());
        verify(persistService, never()).findByOrderNo(anyString());
    }

    @Test
    void swallowsSingleFailureWithoutBreakingBatch() {
        when(persistService.findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt()))
                .thenReturn(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.of(trade("399.00")));
        doThrow(new IllegalStateException("状态已变"))
                .when(paymentService)
                .applyChannelPaid(anyString(), anyString(), anyString(), any());

        job.queryWaitingPayments();

        verify(paymentService).applyChannelPaid(anyString(), anyString(), anyString(), any());
    }

    /** 满批必须继续往下翻，否则积压时窗口内靠后的单永远轮不到 */
    @Test
    void should_page_through_when_batch_full() {
        List<PaymentEntity> full = new java.util.ArrayList<>();
        for (int i = 0; i < 50; i++) {
            PaymentEntity p = payment("PAY-" + i);
            p.setId((long) (1000 - i));
            // 游标要和排序键同构：排序是 (create_time desc, id desc)，createTime 为空就不该翻页
            p.setCreateTime(LAST_CREATE_TIME);
            full.add(p);
        }
        when(persistService.findStaleWaiting(anyLong(), anyLong(), isNull(), eq(0L), anyInt()))
                .thenReturn(full);
        when(persistService.findStaleWaiting(anyLong(), anyLong(), eq(LAST_CREATE_TIME), eq(951L), anyInt()))
                .thenReturn(List.of());
        when(queryGateway.queryPaid(anyString())).thenReturn(Optional.empty());

        job.queryWaitingPayments();

        // 第二批必须从第一批最后一条的 id 继续（951 = 1000 - 49）
        verify(persistService).findStaleWaiting(anyLong(), anyLong(), eq(LAST_CREATE_TIME), eq(951L), anyInt());
    }

    /** 满批但末行没有 create_time：不能翻页，否则游标永远是同一个位置，死循环 */
    @Test
    void should_not_page_when_last_row_lacks_create_time() {
        List<PaymentEntity> full = new java.util.ArrayList<>();
        for (int i = 0; i < 50; i++) {
            PaymentEntity p = payment("PAY-" + i);
            p.setId((long) (1000 - i));
            full.add(p); // 故意不设 createTime
        }
        when(persistService.findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt()))
                .thenReturn(full);
        when(queryGateway.queryPaid(anyString())).thenReturn(Optional.empty());

        job.queryWaitingPayments();

        verify(persistService, org.mockito.Mockito.times(1))
                .findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt());
    }

    /** 不满一批说明扫到底了，不该再发一次空查询 */
    @Test
    void should_stop_when_batch_not_full() {
        when(persistService.findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt()))
                .thenReturn(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid(anyString())).thenReturn(Optional.empty());

        job.queryWaitingPayments();

        verify(persistService, org.mockito.Mockito.times(1))
                .findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt());
    }
}
