package com.yichen.payment.callback;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.payment.service.PaymentService;
import java.math.BigDecimal;
import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.Map;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

/**
 * 回调处理顺序：验签 → 过滤非成功 → nonce 去重 → 推进支付单。
 * 每一步失败都不能让业务侧被调用。
 */
class PaymentCallbackServiceTest {

    private static final String SECRET = "callback-test-secret";
    private static final Duration SKEW = Duration.ofMinutes(5);

    private final RedisCacheHelper cacheHelper = mock(RedisCacheHelper.class);
    private final PaymentService paymentService = mock(PaymentService.class);
    private PaymentCallbackProperties properties;
    private PaymentCallbackService callbackService;

    @BeforeEach
    void setUp() {
        properties = new PaymentCallbackProperties();
        properties.setMaxSkew(SKEW);
        Map<String, PaymentCallbackProperties.Channel> channels = new LinkedHashMap<>();
        PaymentCallbackProperties.Channel channel = new PaymentCallbackProperties.Channel();
        channel.setSecret(SECRET);
        channels.put("mock", channel);
        properties.setChannels(channels);
        callbackService = new PaymentCallbackService(properties, cacheHelper, paymentService);
    }

    private PaymentCallbackRequest request(String status) {
        return new PaymentCallbackRequest(
                "PAY-1", "TRADE-1", new BigDecimal("399.00"), status, System.currentTimeMillis(), "nonce-1");
    }

    private String sign(PaymentCallbackRequest request) {
        return PaymentCallbackSigner.sign("mock", request, SECRET);
    }

    @Test
    void acceptsValidCallback() {
        PaymentCallbackRequest request = request("SUCCESS");
        when(cacheHelper.markIfAbsent(anyString(), any())).thenReturn(true);
        when(paymentService.applyChannelPaid("mock", "PAY-1", "TRADE-1", request.amount()))
                .thenReturn(new PaymentCallbackAck("PAY-1", "OD1", request.amount(), "PAID", true, false));

        PaymentCallbackAck ack = callbackService.handle("mock", request, sign(request));

        assertThat(ack.accepted()).isTrue();
        assertThat(ack.duplicated()).isFalse();
        verify(cacheHelper).markIfAbsent(anyString(), eq(SKEW.plusMinutes(5)));
    }

    @Test
    void rejectsBadSignatureBeforeTouchingBusiness() {
        PaymentCallbackRequest request = request("SUCCESS");

        assertThatThrownBy(() -> callbackService.handle("mock", request, "deadbeef"))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.PAYMENT_CALLBACK_INVALID.getCode());
        verify(paymentService, never()).applyChannelPaid(any(), any(), any(), any());
    }

    @Test
    void rejectsUnknownChannel() {
        PaymentCallbackRequest request = request("SUCCESS");

        assertThatThrownBy(() -> callbackService.handle("unknown", request, sign(request)))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("未知支付渠道");
        verify(cacheHelper, never()).markIfAbsent(anyString(), any());
    }

    @Test
    void rejectsReplayedNonce() {
        PaymentCallbackRequest request = request("SUCCESS");
        when(cacheHelper.markIfAbsent(anyString(), any())).thenReturn(false);

        assertThatThrownBy(() -> callbackService.handle("mock", request, sign(request)))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.PAYMENT_CALLBACK_REPLAY.getCode());
        verify(paymentService, never()).applyChannelPaid(any(), any(), any(), any());
    }

    @Test
    void ignoresNonSuccessStatus() {
        PaymentCallbackRequest request = request("CLOSED");

        PaymentCallbackAck ack = callbackService.handle("mock", request, sign(request));

        assertThat(ack.accepted()).isFalse();
        assertThat(ack.status()).isEqualTo("CLOSED");
        verify(paymentService, never()).applyChannelPaid(any(), any(), any(), any());
        verify(cacheHelper, never()).markIfAbsent(anyString(), any());
    }
}
