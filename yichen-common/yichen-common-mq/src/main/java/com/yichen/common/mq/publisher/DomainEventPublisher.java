package com.yichen.common.mq.publisher;

import com.yichen.common.mq.codec.EventEnvelopeCodec;
import com.yichen.common.mq.event.EventEnvelope;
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

    private final KafkaTemplate<String, String> kafkaTemplate;
    private final EventEnvelopeCodec codec;

    public DomainEventPublisher(KafkaTemplate<String, String> kafkaTemplate, EventEnvelopeCodec codec) {
        this.kafkaTemplate = kafkaTemplate;
        this.codec = codec;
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
