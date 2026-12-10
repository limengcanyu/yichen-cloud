package com.yichen.payment.callback;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatCode;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import java.math.BigDecimal;
import java.time.Duration;
import java.util.Locale;
import org.junit.jupiter.api.Test;

/**
 * 回调验签：金额归一、大小写不敏感、篡改必失败、过期必失败。
 */
class PaymentCallbackSignerTest {

    private static final String SECRET = "test-secret";
    private static final Duration SKEW = Duration.ofMinutes(5);

    private PaymentCallbackRequest request(String amount, long timestamp) {
        return new PaymentCallbackRequest("PAY-1", "TRADE-1", new BigDecimal(amount), "SUCCESS", timestamp, "nonce-1");
    }

    @Test
    void canonicalNormalizesAmountScale() {
        long now = System.currentTimeMillis();

        assertThat(PaymentCallbackSigner.canonical("mock", request("399.0", now)))
                .isEqualTo(PaymentCallbackSigner.canonical("mock", request("399.00", now)));
        assertThat(PaymentCallbackSigner.sign("mock", request("399.0", now), SECRET))
                .isEqualTo(PaymentCallbackSigner.sign("mock", request("399.00", now), SECRET));
    }

    @Test
    void verifyAcceptsValidSignature() {
        long now = System.currentTimeMillis();
        PaymentCallbackRequest request = request("399.00", now);
        String signature = PaymentCallbackSigner.sign("mock", request, SECRET);

        assertThatCode(() -> PaymentCallbackSigner.verify("mock", request, signature, SECRET, SKEW))
                .doesNotThrowAnyException();
    }

    @Test
    void verifyIsCaseInsensitiveOnHex() {
        long now = System.currentTimeMillis();
        PaymentCallbackRequest request = request("399.00", now);
        String signature = PaymentCallbackSigner.sign("mock", request, SECRET).toUpperCase(Locale.ROOT);

        assertThatCode(() -> PaymentCallbackSigner.verify("mock", request, signature, SECRET, SKEW))
                .doesNotThrowAnyException();
    }

    @Test
    void verifyRejectsTamperedAmount() {
        long now = System.currentTimeMillis();
        PaymentCallbackRequest original = request("399.00", now);
        String signature = PaymentCallbackSigner.sign("mock", original, SECRET);
        PaymentCallbackRequest tampered = request("0.01", now);

        assertThatThrownBy(() -> PaymentCallbackSigner.verify("mock", tampered, signature, SECRET, SKEW))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.PAYMENT_CALLBACK_INVALID.getCode());
    }

    @Test
    void verifyRejectsSignatureFromAnotherChannel() {
        long now = System.currentTimeMillis();
        PaymentCallbackRequest request = request("399.00", now);
        String signature = PaymentCallbackSigner.sign("wechat", request, SECRET);

        assertThatThrownBy(() -> PaymentCallbackSigner.verify("mock", request, signature, SECRET, SKEW))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("签名");
    }

    @Test
    void verifyRejectsExpiredTimestamp() {
        long stale = System.currentTimeMillis() - Duration.ofMinutes(10).toMillis();
        PaymentCallbackRequest request = request("399.00", stale);
        String signature = PaymentCallbackSigner.sign("mock", request, SECRET);

        assertThatThrownBy(() -> PaymentCallbackSigner.verify("mock", request, signature, SECRET, SKEW))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("时间戳");
    }

    @Test
    void verifyRejectsMissingSignature() {
        assertThatThrownBy(() -> PaymentCallbackSigner.verify(
                        "mock", request("399.00", System.currentTimeMillis()), " ", SECRET, SKEW))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("缺少签名");
    }

    @Test
    void verifyRejectsChannelWithoutSecret() {
        assertThatThrownBy(() -> PaymentCallbackSigner.verify(
                        "mock", request("399.00", System.currentTimeMillis()), "abc", null, SKEW))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("未配置回调密钥");
    }
}
