package com.yichen.payment.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.dto.PaymentCloseResult;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import com.yichen.payment.channel.ChannelQueryGateway;
import com.yichen.payment.channel.ChannelTradeResult;
import com.yichen.payment.entity.PaymentEntity;
import java.math.BigDecimal;
import java.util.Optional;
import org.junit.jupiter.api.Test;

/**
 * 关单前关闭支付单：先问渠道再改库，钱收了就不许关单。
 */
class PaymentCloseTest {

    private final PaymentPersistService persistService = mock(PaymentPersistService.class);
    private final DomainEventPublisher eventPublisher = mock(DomainEventPublisher.class);
    private final ChannelQueryGateway channelQueryGateway = mock(ChannelQueryGateway.class);
    private final PaymentService paymentService =
            new PaymentService(persistService, eventPublisher, channelQueryGateway);

    private PaymentEntity payment(String status) {
        PaymentEntity payment = new PaymentEntity();
        payment.setPaymentNo("PAY-1");
        payment.setOrderNo("OD1");
        payment.setUserId(1L);
        payment.setAmount(new BigDecimal("399.00"));
        payment.setStatus(status);
        payment.setPayTime(java.time.LocalDateTime.now());
        return payment;
    }

    @Test
    void returnsNullWhenOrderHasNoPayment() {
        when(persistService.findByOrderNo("OD1")).thenReturn(null);

        assertThat(paymentService.closeForOrder("OD1")).isNull();
        verify(persistService, never()).markClosedIfWaiting(anyString());
    }

    @Test
    void keepsPaidPaymentUntouched() {
        when(persistService.findByOrderNo("OD1")).thenReturn(payment("PAID"));

        PaymentCloseResult result = paymentService.closeForOrder("OD1");

        assertThat(result.paid()).isTrue();
        assertThat(result.closed()).isFalse();
        // 已支付的单连渠道都不用问，更不能改状态
        verify(channelQueryGateway, never()).queryPaid(anyString());
        verify(persistService, never()).markClosedIfWaiting(anyString());
    }

    @Test
    void closesWhenChannelHasNoTrade() {
        when(persistService.findByOrderNo("OD1")).thenReturn(payment("WAIT_PAY"));
        when(channelQueryGateway.queryPaid("PAY-1")).thenReturn(Optional.empty());
        when(persistService.markClosedIfWaiting("PAY-1")).thenReturn(true);

        PaymentCloseResult result = paymentService.closeForOrder("OD1");

        assertThat(result.closed()).isTrue();
        assertThat(result.status()).isEqualTo("CLOSED");
        assertThat(result.paid()).isFalse();
    }

    /** 渠道说收了钱：不能关单，改走补付，并发出支付成功事件让订单侧推进 */
    @Test
    void turnsPaidWhenChannelAlreadyCollectedMoney() {
        PaymentEntity waiting = payment("WAIT_PAY");
        when(persistService.findByOrderNo("OD1")).thenReturn(waiting);
        when(channelQueryGateway.queryPaid("PAY-1"))
                .thenReturn(Optional.of(new ChannelTradeResult("MOCKQ1", new BigDecimal("399.00"), true)));
        // 第一次是 applyChannelPaid 进来读单，第二次是关闭后回查最新状态
        when(persistService.requireByPaymentNo("PAY-1"))
                .thenReturn(payment("WAIT_PAY"))
                .thenReturn(payment("PAID"));
        when(persistService.markPaidIfWaiting(anyString(), any(), anyString(), anyString()))
                .thenReturn(true);

        PaymentCloseResult result = paymentService.closeForOrder("OD1");

        assertThat(result.paid()).isTrue();
        verify(persistService, never()).markClosedIfWaiting(anyString());
        verify(eventPublisher).publish(anyString(), any());
    }

    /** 渠道查不到不等于"没付"：抛出去让关单任务跳过这一轮，不能在状态不明时关单 */
    @Test
    void refusesToCloseWhenChannelQueryFails() {
        when(persistService.findByOrderNo("OD1")).thenReturn(payment("WAIT_PAY"));
        when(channelQueryGateway.queryPaid("PAY-1")).thenThrow(new IllegalStateException("channel timeout"));

        assertThatThrownBy(() -> paymentService.closeForOrder("OD1"))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.SERVICE_UNAVAILABLE.getCode());
        verify(persistService, never()).markClosedIfWaiting(anyString());
    }

    /** 条件更新 0 行说明回调抢先改了状态：回查拿到真实状态，绝不覆盖 */
    @Test
    void reReadsStatusWhenConcurrentCallbackWins() {
        when(persistService.findByOrderNo("OD1")).thenReturn(payment("WAIT_PAY"));
        when(channelQueryGateway.queryPaid("PAY-1")).thenReturn(Optional.empty());
        when(persistService.markClosedIfWaiting("PAY-1")).thenReturn(false);
        when(persistService.requireByPaymentNo("PAY-1")).thenReturn(payment("PAID"));

        PaymentCloseResult result = paymentService.closeForOrder("OD1");

        assertThat(result.paid()).isTrue();
        assertThat(result.closed()).isFalse();
    }

    /** 已经关过的单重复调用：幂等返回 CLOSED，不再碰渠道 */
    @Test
    void returnsClosedForAlreadyClosedPayment() {
        when(persistService.findByOrderNo("OD1")).thenReturn(payment("CLOSED"));

        PaymentCloseResult result = paymentService.closeForOrder("OD1");

        assertThat(result.status()).isEqualTo("CLOSED");
        assertThat(result.closed()).isFalse();
        verify(channelQueryGateway, never()).queryPaid(anyString());
    }

    /** 渠道金额和支付单不一致：applyChannelPaid 抛错，关单任务跳过，交给人工 */
    @Test
    void refusesWhenChannelAmountMismatch() {
        when(persistService.findByOrderNo("OD1")).thenReturn(payment("WAIT_PAY"));
        when(persistService.requireByPaymentNo("PAY-1")).thenReturn(payment("WAIT_PAY"));
        when(channelQueryGateway.queryPaid("PAY-1"))
                .thenReturn(Optional.of(new ChannelTradeResult("MOCKQ1", new BigDecimal("1.00"), true)));

        assertThatThrownBy(() -> paymentService.closeForOrder("OD1"))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.PAYMENT_AMOUNT_MISMATCH.getCode());
        verify(persistService, never()).markClosedIfWaiting(anyString());
    }
}
