package com.yichen.payment.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.dto.PaymentCreateRequest;
import com.yichen.api.dto.PaymentCreateResponse;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import com.yichen.payment.channel.ChannelQueryGateway;
import com.yichen.payment.entity.PaymentEntity;
import java.math.BigDecimal;
import org.junit.jupiter.api.Test;
import org.springframework.dao.DuplicateKeyException;

/**
 * 建单并发：唯一键冲突是正常并发结果，重试后应返回已有支付单而不是 500。
 */
class PaymentServiceTest {

    private final PaymentPersistService persistService = mock(PaymentPersistService.class);
    private final ChannelQueryGateway channelQueryGateway = mock(ChannelQueryGateway.class);
    private final PaymentService paymentService =
            new PaymentService(persistService, mock(DomainEventPublisher.class), channelQueryGateway);

    @Test
    void should_return_existing_payment_after_conflict() {
        when(persistService.createOrReuse(any()))
                .thenThrow(new DuplicateKeyException("uk_order_status"))
                .thenReturn(payment("PAY-EXISTING", "OD3"));

        PaymentCreateResponse response = paymentService.create(new PaymentCreateRequest("OD3", BigDecimal.TEN, 1L));

        assertThat(response.paymentNo()).isEqualTo("PAY-EXISTING");
        verify(persistService, times(2)).createOrReuse(any());
    }

    @Test
    void should_create_new_payment_without_conflict() {
        when(persistService.createOrReuse(any())).thenAnswer(invocation -> invocation.getArgument(0));

        PaymentCreateResponse response = paymentService.create(new PaymentCreateRequest("OD4", BigDecimal.ONE, 2L));

        assertThat(response.status()).isEqualTo("WAIT_PAY");
        assertThat(response.paymentNo()).startsWith("PAY");
        verify(persistService, times(1)).createOrReuse(any());
    }

    private PaymentEntity payment(String paymentNo, String orderNo) {
        PaymentEntity payment = new PaymentEntity();
        payment.setPaymentNo(paymentNo);
        payment.setOrderNo(orderNo);
        payment.setUserId(1L);
        payment.setAmount(BigDecimal.TEN);
        payment.setStatus("WAIT_PAY");
        return payment;
    }
}
