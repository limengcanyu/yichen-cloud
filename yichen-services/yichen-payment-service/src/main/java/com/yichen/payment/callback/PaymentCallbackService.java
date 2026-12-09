package com.yichen.payment.callback;

import com.yichen.common.cache.CacheKeys;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.payment.service.PaymentService;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Service;

/**
 * 渠道异步通知处理。顺序刻意固定：
 * 验签（含时间戳窗口）→ 过滤非成功状态 → nonce 去重 → 金额核对 → 推进支付单。
 *
 * <p>nonce 放在业务之前是为了挡重放洪水；金额核对放在推进之前，是因为"签过名但金额不对"
 * 只可能是渠道侧串单或被中间人换了金额，这种绝不能把订单判成已支付。
 */
@Service
public class PaymentCallbackService {

    private static final Logger log = LoggerFactory.getLogger(PaymentCallbackService.class);
    private static final String CHANNEL_SUCCESS = "SUCCESS";

    private final PaymentCallbackProperties properties;
    private final RedisCacheHelper cacheHelper;
    private final PaymentService paymentService;

    public PaymentCallbackService(PaymentCallbackProperties properties, RedisCacheHelper cacheHelper,
                                  PaymentService paymentService) {
        this.properties = properties;
        this.cacheHelper = cacheHelper;
        this.paymentService = paymentService;
    }

    public PaymentCallbackAck handle(String channel, PaymentCallbackRequest request, String signature) {
        PaymentCallbackProperties.Channel config = properties.getChannels().get(channel);
        if (config == null) {
            throw PaymentCallbackErrors.invalid("未知支付渠道：" + channel);
        }
        PaymentCallbackSigner.verify(channel, request, signature, config.getSecret(), properties.getMaxSkew());

        if (!CHANNEL_SUCCESS.equalsIgnoreCase(request.status())) {
            // 支付失败/关闭也走回调，签名已通过，直接确认收到，不推进状态
            log.info("渠道通知非成功状态，忽略 channel={} paymentNo={} status={}", channel,
                    request.paymentNo(), request.status());
            return PaymentCallbackAck.ignored(request);
        }

        boolean first = cacheHelper.markIfAbsent(
                CacheKeys.paymentCallbackNonce(channel, request.nonce()), properties.getNonceTtl());
        if (!first) {
            throw new BizException(ErrorCode.PAYMENT_CALLBACK_REPLAY, "重复的回调通知");
        }

        PaymentCallbackAck ack = paymentService.applyChannelPaid(channel, request.paymentNo(),
                request.channelTradeNo(), request.amount());
        log.info("渠道回调处理完成 channel={} paymentNo={} duplicated={}", channel, request.paymentNo(),
                ack.duplicated());
        return ack;
    }
}
