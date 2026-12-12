package com.yichen.payment.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import com.yichen.payment.callback.PaymentCallbackAck;
import com.yichen.payment.channel.ChannelQueryGateway;
import com.yichen.payment.entity.PaymentEntity;
import java.math.BigDecimal;
import org.junit.jupiter.api.Test;

/**
 * 渠道回调推进支付单：金额必须一致，已支付幂等不发事件，条件更新失败也算重复。
 */
class PaymentChannelPaidTest {

    private final PaymentPersistService persistService = mock(PaymentPersistService.class);
    private final ChannelQueryGateway channelQueryGateway = mock(ChannelQueryGateway.class);
    private final DomainEventPublisher eventPublisher = mock(DomainEventPublisher.class);
    private final PaymentService paymentService =
            new PaymentService(persistService, eventPublisher, channelQueryGateway);

    private PaymentEntity payment(String status) {
        PaymentEntity payment = new PaymentEntity();
        payment.setPaymentNo("PAY-1");
        payment.setOrderNo("OD1");
        payment.setUserId(1L);
        payment.setAmount(new BigDecimal("399.00"));
        payment.setStatus(status);
        return payment;
    }

    @Test
    void keepsCallbackSuccessfulWhenEventPublishFails() {
        when(persistService.requireByPaymentNo("PAY-1")).thenReturn(payment("WAIT_PAY"));
        when(persistService.markPaidIfWaiting(anyString(), any(), anyString(), anyString()))
                .thenReturn(true);
        doThrow(new RuntimeException("kafka is down")).when(eventPublisher).publish(anyString(), any());

        PaymentCallbackAck ack = paymentService.applyChannelPaid("mock", "PAY-1", "TRADE-1", new BigDecimal("399.00"));

        // 支付单已经是 PAID，事件发不出去不能把回调打成 500（渠道会一直重试）
        assertThat(ack.duplicated()).isFalse();
        assertThat(ack.paymentNo()).isEqualTo("PAY-1");
    }

    @Test
    void rejectsAmountMismatch() {
        when(persistService.requireByPaymentNo("PAY-1")).thenReturn(payment("WAIT_PAY"));

        assertThatThrownBy(() -> paymentService.applyChannelPaid("mock", "PAY-1", "TRADE-1", new BigDecimal("0.01")))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.PAYMENT_AMOUNT_MISMATCH.getCode());
        verify(persistService, never()).markPaidIfWaiting(anyString(), any(), anyString(), anyString());
    }

    @Test
    void returnsDuplicatedWhenAlreadyPaid() {
        when(persistService.requireByPaymentNo("PAY-1")).thenReturn(payment("PAID"));

        PaymentCallbackAck ack = paymentService.applyChannelPaid("mock", "PAY-1", "TRADE-1", new BigDecimal("399.00"));

        assertThat(ack.duplicated()).isTrue();
        verify(eventPublisher, never()).publish(anyString(), any());
    }

    @Test
    void publishesEventOnlyWhenStateActuallyChanges() {
        PaymentEntity waiting = payment("WAIT_PAY");
        when(persistService.requireByPaymentNo("PAY-1")).thenReturn(waiting);
        when(persistService.markPaidIfWaiting(anyString(), any(), anyString(), anyString()))
                .thenReturn(true);

        PaymentCallbackAck ack = paymentService.applyChannelPaid("mock", "PAY-1", "TRADE-1", new BigDecimal("399"));

        assertThat(ack.duplicated()).isFalse();
        assertThat(ack.status()).isEqualTo("PAID");
        verify(eventPublisher).publish(anyString(), any());
    }

    @Test
    void noEventWhenConcurrentCallbackWins() {
        when(persistService.requireByPaymentNo("PAY-1"))
                .thenReturn(payment("WAIT_PAY"))
                .thenReturn(payment("PAID"));
        when(persistService.markPaidIfWaiting(anyString(), any(), anyString(), anyString()))
                .thenReturn(false);

        PaymentCallbackAck ack = paymentService.applyChannelPaid("mock", "PAY-1", "TRADE-1", new BigDecimal("399"));

        assertThat(ack.duplicated()).isTrue();
        verify(eventPublisher, never()).publish(anyString(), any());
    }

    @Test
    void rejectsClosedPayment() {
        when(persistService.requireByPaymentNo("PAY-1")).thenReturn(payment("CLOSED"));

        assertThatThrownBy(() -> paymentService.applyChannelPaid("mock", "PAY-1", "TRADE-1", new BigDecimal("399")))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.PAYMENT_STATUS_INVALID.getCode());
    }
}
