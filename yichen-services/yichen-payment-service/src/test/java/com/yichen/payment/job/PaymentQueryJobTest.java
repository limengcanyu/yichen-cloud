package com.yichen.payment.job;

import com.yichen.payment.callback.PaymentCallbackAck;
import com.yichen.payment.channel.ChannelQueryGateway;
import com.yichen.payment.channel.ChannelTradeResult;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.service.PaymentPersistService;
import com.yichen.payment.service.PaymentService;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.test.util.ReflectionTestUtils;

import java.math.BigDecimal;
import java.util.List;
import java.util.Optional;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

/**
 * 主动查单：渠道没付就什么都不做；金额不一致宁可不动；单笔异常不影响整批。
 */
class PaymentQueryJobTest {

    private final PaymentPersistService persistService = mock(PaymentPersistService.class);
    private final PaymentService paymentService = mock(PaymentService.class);
    private final ChannelQueryGateway queryGateway = mock(ChannelQueryGateway.class);
    private final PaymentQueryJob job = new PaymentQueryJob(persistService, paymentService, queryGateway);

    @BeforeEach
    void setUp() {
        ReflectionTestUtils.setField(job, "staleMinutes", 2L);
        ReflectionTestUtils.setField(job, "batchSize", 50);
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
        when(persistService.findStaleWaiting(anyLong(), anyInt())).thenReturn(List.of());

        job.queryWaitingPayments();

        verify(queryGateway, never()).queryPaid(anyString());
    }

    @Test
    void skipsWhenChannelSaysUnpaid() {
        when(persistService.findStaleWaiting(anyLong(), anyInt())).thenReturn(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.empty());

        job.queryWaitingPayments();

        verify(paymentService, never()).applyChannelPaid(anyString(), anyString(), anyString(), any());
    }

    @Test
    void appliesWhenChannelPaidAndAmountMatches() {
        when(persistService.findStaleWaiting(anyLong(), anyInt())).thenReturn(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.of(trade("399.00")));
        when(paymentService.applyChannelPaid(eq("mock"), eq("PAY-1"), eq("TRADE-399.00"), any()))
                .thenReturn(new PaymentCallbackAck("PAY-1", "OD-PAY-1", new BigDecimal("399.00"), "PAID",
                        true, false));

        job.queryWaitingPayments();

        verify(paymentService).applyChannelPaid("mock", "PAY-1", "TRADE-399.00", new BigDecimal("399.00"));
    }

    @Test
    void refusesWhenAmountDiffers() {
        when(persistService.findStaleWaiting(anyLong(), anyInt())).thenReturn(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.of(trade("0.01")));

        job.queryWaitingPayments();

        verify(paymentService, never()).applyChannelPaid(anyString(), anyString(), anyString(), any());
    }

    @Test
    void continuesBatchWhenOnePaymentFails() {
        when(persistService.findStaleWaiting(anyLong(), anyInt()))
                .thenReturn(List.of(payment("PAY-1"), payment("PAY-2")));
        when(queryGateway.queryPaid("PAY-1")).thenThrow(new IllegalStateException("渠道超时"));
        when(queryGateway.queryPaid("PAY-2")).thenReturn(Optional.of(trade("399.00")));
        when(paymentService.applyChannelPaid(anyString(), eq("PAY-2"), anyString(), any()))
                .thenReturn(new PaymentCallbackAck("PAY-2", "OD-PAY-2", new BigDecimal("399.00"), "PAID",
                        true, false));

        job.queryWaitingPayments();

        verify(paymentService).applyChannelPaid(anyString(), eq("PAY-2"), anyString(), any());
    }

    @Test
    void doesNotCountDuplicatedAsFix() {
        when(persistService.findStaleWaiting(anyLong(), anyInt())).thenReturn(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.of(trade("399.00")));
        when(paymentService.applyChannelPaid(anyString(), anyString(), anyString(), any()))
                .thenReturn(new PaymentCallbackAck("PAY-1", "OD-PAY-1", new BigDecimal("399.00"), "PAID",
                        true, true));

        job.queryWaitingPayments();

        verify(paymentService).applyChannelPaid(anyString(), anyString(), anyString(), any());
        verify(persistService, never()).findByOrderNo(anyString());
    }

    @Test
    void swallowsSingleFailureWithoutBreakingBatch() {
        when(persistService.findStaleWaiting(anyLong(), anyInt())).thenReturn(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.of(trade("399.00")));
        doThrow(new IllegalStateException("状态已变")).when(paymentService)
                .applyChannelPaid(anyString(), anyString(), anyString(), any());

        job.queryWaitingPayments();

        verify(paymentService).applyChannelPaid(anyString(), anyString(), anyString(), any());
    }
}
