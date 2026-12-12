package com.yichen.payment.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.common.core.context.LoginUser;
import com.yichen.common.core.context.UserContext;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import com.yichen.payment.channel.ChannelQueryGateway;
import com.yichen.payment.entity.PaymentEntity;
import java.math.BigDecimal;
import java.util.List;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.test.util.ReflectionTestUtils;

/**
 * 模拟支付开关：关掉后这条"点一下就付成功"的路径必须彻底不可用，且不触碰任何数据。
 */
class MockPayToggleTest {

    private final PaymentPersistService persistService = mock(PaymentPersistService.class);
    private final ChannelQueryGateway channelQueryGateway = mock(ChannelQueryGateway.class);
    private final DomainEventPublisher eventPublisher = mock(DomainEventPublisher.class);
    private final PaymentService paymentService =
            new PaymentService(persistService, eventPublisher, channelQueryGateway);

    @BeforeEach
    void setUp() {
        UserContext.set(new LoginUser(100L, "demo", List.of("USER")));
    }

    @AfterEach
    void tearDown() {
        UserContext.clear();
    }

    private PaymentEntity payment() {
        PaymentEntity payment = new PaymentEntity();
        payment.setPaymentNo("PAY-1");
        payment.setOrderNo("OD1");
        payment.setUserId(100L);
        payment.setAmount(new BigDecimal("399.00"));
        payment.setStatus("WAIT_PAY");
        return payment;
    }

    @Test
    void refusesMockPayWhenDisabled() {
        ReflectionTestUtils.setField(paymentService, "mockPayEnabled", false);

        assertThatThrownBy(() -> paymentService.mockPay("PAY-1"))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.FORBIDDEN.getCode());
        verify(persistService, never()).requireByPaymentNo(anyString());
        verify(persistService, never()).markPaidIfWaiting(anyString(), any(), anyString(), anyString());
    }

    @Test
    void stillWorksWhenEnabled() {
        ReflectionTestUtils.setField(paymentService, "mockPayEnabled", true);
        when(persistService.requireByPaymentNo("PAY-1")).thenReturn(payment());
        when(persistService.markPaidIfWaiting(anyString(), any(), anyString(), any()))
                .thenReturn(true);

        assertThat(paymentService.mockPay("PAY-1").status()).isEqualTo("PAID");
        verify(eventPublisher).publish(anyString(), any());
    }
}
