package com.yichen.common.mq.publisher;

import com.yichen.common.mq.codec.EventEnvelopeCodec;
import com.yichen.common.mq.event.EventEnvelope;
import com.yichen.common.mq.event.KafkaTopics;
import java.util.concurrent.CompletableFuture;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.kafka.core.KafkaTemplate;
import org.springframework.kafka.support.SendResult;

/**
 * 事件发布器。统一 key = bizKey，保证同一业务主体的事件进入同一分区、顺序消费。
 */
public class DomainEventPublisher {

    private static final Logger log = LoggerFactory.getLogger(DomainEventPublisher.class);

    /** 预热重试次数与间隔：每次最多等 max.block.ms，三次足够元数据落地 */
    private static final int WARMUP_ATTEMPTS = 3;

    private static final long WARMUP_RETRY_PAUSE_MS = 500;

    private final KafkaTemplate<String, String> kafkaTemplate;
    private final EventEnvelopeCodec codec;

    public DomainEventPublisher(KafkaTemplate<String, String> kafkaTemplate, EventEnvelopeCodec codec) {
        this.kafkaTemplate = kafkaTemplate;
        this.codec = codec;
    }

    /**
     * 启动时预热生产者。
     *
     * <p>{@link KafkaTemplate} 是懒初始化的：第一笔业务消息才去建连接、拉元数据。
     * 而 {@code max.block.ms} 配的是 500ms（为了让 Kafka 挂掉时别拖慢主流程），
     * 首次拉元数据经常超过这个时间，于是「服务重启后的第一笔支付」事件必然发失败。
     *
     * <p>实测：payment 重启后立刻打一笔支付，回调 200 但日志里「支付成功事件发送失败」1 条，
     * 订单停在 PENDING_PAYMENT 直到对账任务 2 分钟后补上。预热把这段开销挪到启动期。
     *
     * <p>预热失败不影响启动：Kafka 本来就没起的时候这里会 warn，业务照常可用，
     * 只是首条消息仍可能丢，由对账兜底。
     */
    public void warmUp() {
        for (String topic : new String[] {KafkaTopics.ORDER_CREATED, KafkaTopics.PAYMENT_SUCCEEDED}) {
            warmUpTopic(topic);
        }
    }

    /**
     * 单个 topic 的预热。第一次调用通常会以「Topic ... not present in metadata after 500 ms」超时：
     * producer 刚创建，元数据请求还在路上，而 {@code partitionsFor} 最多只等 max.block.ms。
     * 重试一两次就能拿到，这也是实测出来的——第一次预热失败，首条消息却成功了，
     * 因为它顺带把后台的元数据拉取启动了。
     */
    private void warmUpTopic(String topic) {
        for (int attempt = 1; attempt <= WARMUP_ATTEMPTS; attempt++) {
            try {
                kafkaTemplate.partitionsFor(topic);
                return;
            } catch (RuntimeException ex) {
                if (attempt == WARMUP_ATTEMPTS) {
                    log.warn("Kafka 生产者预热失败 topic={}，首条消息可能发不出去", topic, ex);
                } else {
                    try {
                        Thread.sleep(WARMUP_RETRY_PAUSE_MS);
                    } catch (InterruptedException ie) {
                        Thread.currentThread().interrupt();
                        return;
                    }
                }
            }
        }
    }

    public void publish(String topic, EventEnvelope envelope) {
        String message = codec.encode(envelope);
        CompletableFuture<SendResult<String, String>> future = kafkaTemplate.send(topic, envelope.bizKey(), message);
        future.whenComplete((result, ex) -> {
            if (ex != null) {
                log.error("事件发送失败 topic={} eventId={}", topic, envelope.eventId(), ex);
            } else if (log.isDebugEnabled()) {
                log.debug(
                        "事件发送成功 topic={} partition={} offset={}",
                        topic,
                        result.getRecordMetadata().partition(),
                        result.getRecordMetadata().offset());
            }
        });
    }
}
