package com.yichen.order.listener;

import com.yichen.api.client.RefundClient;
import com.yichen.api.dto.RefundCreateRequest;
import com.yichen.api.dto.RefundInfoDTO;
import com.yichen.api.event.PaymentSucceededPayload;
import com.yichen.common.cache.CacheKeys;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.api.Result;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.mq.codec.EventEnvelopeCodec;
import com.yichen.common.mq.event.EventEnvelope;
import com.yichen.common.mq.event.KafkaTopics;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.service.OrderPersistService;
import java.time.Duration;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.kafka.annotation.KafkaListener;
import org.springframework.stereotype.Component;

/**
 * 支付成功事件消费者。
 * 幂等做法：先查已消费标记，业务处理成功后再写标记；处理失败则不写，靠 Kafka 重投。
 */
@Component
public class PaymentSucceededListener {

    private static final Logger log = LoggerFactory.getLogger(PaymentSucceededListener.class);
    private static final Duration CONSUMED_TTL = Duration.ofDays(3);

    private final EventEnvelopeCodec codec;
    private final RedisCacheHelper cacheHelper;
    private final OrderPersistService persistService;
    private final RefundClient refundClient;

    public PaymentSucceededListener(
            EventEnvelopeCodec codec,
            RedisCacheHelper cacheHelper,
            OrderPersistService persistService,
            RefundClient refundClient) {
        this.codec = codec;
        this.cacheHelper = cacheHelper;
        this.persistService = persistService;
        this.refundClient = refundClient;
    }

    @KafkaListener(topics = KafkaTopics.PAYMENT_SUCCEEDED, groupId = "yichen-order-service")
    public void onMessage(String message) {
        EventEnvelope envelope = codec.decode(message);
        String consumedKey = CacheKeys.mqConsumed("order-payment", envelope.eventId());
        if (cacheHelper.exists(consumedKey)) {
            log.info("重复事件，跳过处理 eventId={}", envelope.eventId());
            return;
        }
        PaymentSucceededPayload payload = codec.payload(envelope, PaymentSucceededPayload.class);
        boolean changed;
        try {
            changed = persistService.markPaid(payload.orderNo(), payload.paymentNo());
        } catch (BizException ex) {
            // 订单不存在、状态非法这类是业务结论，重投多少次都一样：
            // 记下来并确认消费，避免占着分区反复重试形成毒消息
            if (isLatePaymentForClosedOrder(payload.orderNo(), ex)) {
                // 用户付了钱、订单却已经被超时关单：库存已回补，只能把钱退回去
                createRefund(envelope.eventId(), payload);
            } else {
                log.error(
                        "支付事件无法推进订单，已确认消费 eventId={} orderNo={} code={} message={}",
                        envelope.eventId(),
                        payload.orderNo(),
                        ex.getCode(),
                        ex.getMessage());
            }
            cacheHelper.markIfAbsent(consumedKey, CONSUMED_TTL);
            return;
        }
        cacheHelper.markIfAbsent(consumedKey, CONSUMED_TTL);
        log.info("支付结果处理完成 orderNo={} changed={}", payload.orderNo(), changed);
    }

    /**
     * 建退款单。失败只记 ERROR 留人工，不抛异常：
     * 抛了会触发重投，而重投也解决不了「支付服务不可用」，只会把分区堵住。
     * 正式方案应改成本地消息表 + 定时补发（见 docs/architecture.md）。
     */
    private void createRefund(String eventId, PaymentSucceededPayload payload) {
        try {
            Result<RefundInfoDTO> result = refundClient.create(new RefundCreateRequest(
                    payload.orderNo(), payload.paymentNo(), payload.amount(), "订单已关闭但支付成功，自动退款"));
            RefundInfoDTO refund = result == null ? null : result.data();
            if (refund == null) {
                log.error(
                        "退款建单返回空，需要人工处理 eventId={} orderNo={} paymentNo={} amount={}",
                        eventId,
                        payload.orderNo(),
                        payload.paymentNo(),
                        payload.amount());
                return;
            }
            log.warn(
                    "订单已关闭但收到支付成功，已建退款单 eventId={} orderNo={} refundNo={} status={}",
                    eventId,
                    payload.orderNo(),
                    refund.refundNo(),
                    refund.status());
        } catch (RuntimeException refundEx) {
            log.error(
                    "退款建单失败，需要人工处理 eventId={} orderNo={} paymentNo={} amount={}",
                    eventId,
                    payload.orderNo(),
                    payload.paymentNo(),
                    payload.amount(),
                    refundEx);
        }
    }

    private boolean isLatePaymentForClosedOrder(String orderNo, BizException ex) {
        if (ex.getCode() != ErrorCode.ORDER_STATUS_INVALID.getCode()) {
            return false;
        }
        OrderEntity order = persistService.findByOrderNo(orderNo);
        return order != null && "CANCELLED".equals(order.getStatus());
    }
}
