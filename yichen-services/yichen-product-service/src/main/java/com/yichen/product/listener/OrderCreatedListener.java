package com.yichen.product.listener;

import com.yichen.api.event.OrderCreatedPayload;
import com.yichen.api.event.OrderItemPayload;
import com.yichen.common.cache.CacheKeys;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.mq.codec.EventEnvelopeCodec;
import com.yichen.common.mq.event.EventEnvelope;
import com.yichen.common.mq.event.KafkaTopics;
import com.yichen.product.mapper.ProductMapper;
import java.time.Duration;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.kafka.annotation.KafkaListener;
import org.springframework.stereotype.Component;

/**
 * 订单创建事件消费者：把下单的商品件数累加到商品销量上。
 *
 * <p>这是派生数据，不是账。三件事决定了实现方式：
 * <ul>
 *   <li>累加走数据库 {@code sales_count = sales_count + ?}，不读改写——同商品的多个订单事件
 *       可能被不同线程同时处理，读改写会丢更新；</li>
 *   <li>幂等靠 {@code eventId} 标记（消费成功后才写），与支付事件消费者同一套做法；</li>
 *   <li>不主动清商品详情缓存。热商品一有人下单就清缓存，等于把缓存废掉；销量本身允许滞后，
 *       靠原有的 10 分钟 TTL 自然更新。</li>
 * </ul>
 */
@Component
public class OrderCreatedListener {

    private static final Logger log = LoggerFactory.getLogger(OrderCreatedListener.class);
    private static final Duration CONSUMED_TTL = Duration.ofDays(3);

    private final EventEnvelopeCodec codec;
    private final RedisCacheHelper cacheHelper;
    private final ProductMapper productMapper;

    public OrderCreatedListener(EventEnvelopeCodec codec, RedisCacheHelper cacheHelper, ProductMapper productMapper) {
        this.codec = codec;
        this.cacheHelper = cacheHelper;
        this.productMapper = productMapper;
    }

    @KafkaListener(topics = KafkaTopics.ORDER_CREATED, groupId = "yichen-product-service")
    public void onMessage(String message) {
        EventEnvelope envelope = codec.decode(message);
        String consumedKey = CacheKeys.mqConsumed("product-order-created", envelope.eventId());
        if (cacheHelper.exists(consumedKey)) {
            log.info("重复事件，跳过累加 eventId={}", envelope.eventId());
            return;
        }
        OrderCreatedPayload payload = codec.payload(envelope, OrderCreatedPayload.class);
        int affected = 0;
        for (OrderItemPayload item : payload.items()) {
            // 商品可能已被删除或从未同步过来，影响 0 行不算失败，继续累加其它商品
            affected += productMapper.incrementSales(item.productId(), item.quantity());
        }
        cacheHelper.markIfAbsent(consumedKey, CONSUMED_TTL);
        log.info(
                "销量已累加 orderNo={} 商品数={} 命中行数={}",
                payload.orderNo(),
                payload.items().size(),
                affected);
    }
}
