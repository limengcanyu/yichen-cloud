package com.yichen.payment.callback;

import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.math.BigDecimal;
import java.math.RoundingMode;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.time.Duration;
import java.util.HexFormat;
import java.util.Locale;

/**
 * 回调验签。渠道与商户约定：把"渠道 + 支付单号 + 渠道流水号 + 金额 + 状态 + 时间戳 + nonce"
 * 按固定顺序用 {@code \n} 拼成待签串，用共享密钥做 HMAC-SHA256，十六进制小写放请求头。
 *
 * <p>金额统一按两位小数参与签名，避免 {@code 399.0} 与 {@code 399.00} 签出不同结果。
 * 校验时间戳窗口是为了挡"把昨天的合法通知原样重放"。
 */
public final class PaymentCallbackSigner {

    private static final String ALGORITHM = "HmacSHA256";

    private PaymentCallbackSigner() {
    }

    public static String canonical(String channel, PaymentCallbackRequest request) {
        return channel + "\n"
                + request.paymentNo() + "\n"
                + request.channelTradeNo() + "\n"
                + normalizeAmount(request.amount()) + "\n"
                + request.status() + "\n"
                + request.timestamp() + "\n"
                + request.nonce();
    }

    public static String sign(String channel, PaymentCallbackRequest request, String secret) {
        try {
            Mac mac = Mac.getInstance(ALGORITHM);
            mac.init(new SecretKeySpec(secret.getBytes(StandardCharsets.UTF_8), ALGORITHM));
            byte[] digest = mac.doFinal(canonical(channel, request).getBytes(StandardCharsets.UTF_8));
            return HexFormat.of().formatHex(digest);
        } catch (Exception ex) {
            throw new IllegalStateException("回调签名计算失败", ex);
        }
    }

    /**
     * 验签 + 时间戳校验。失败一律抛 5006，调用方（渠道）无法据此试探出"是签名错还是时间戳过期"。
     */
    public static void verify(String channel, PaymentCallbackRequest request, String signature,
                              String secret, Duration maxSkew) {
        if (signature == null || signature.isBlank()) {
            throw PaymentCallbackErrors.invalid("缺少签名");
        }
        if (secret == null || secret.isBlank()) {
            throw new BizException(ErrorCode.PAYMENT_CALLBACK_INVALID, "渠道未配置回调密钥");
        }
        long skewMillis = Math.abs(System.currentTimeMillis() - request.timestamp());
        if (skewMillis > maxSkew.toMillis()) {
            throw PaymentCallbackErrors.invalid("回调时间戳超出允许窗口");
        }
        String expected = sign(channel, request, secret);
        if (!MessageDigest.isEqual(expected.getBytes(StandardCharsets.UTF_8),
                signature.toLowerCase(Locale.ROOT).getBytes(StandardCharsets.UTF_8))) {
            throw PaymentCallbackErrors.invalid("回调签名校验失败");
        }
    }

    private static String normalizeAmount(BigDecimal amount) {
        return amount.setScale(2, RoundingMode.HALF_UP).toPlainString();
    }
}
