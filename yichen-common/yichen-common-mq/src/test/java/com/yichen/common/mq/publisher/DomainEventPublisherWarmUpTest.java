package com.yichen.common.mq.publisher;

import static org.assertj.core.api.Assertions.assertThatCode;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.common.mq.codec.EventEnvelopeCodec;
import org.apache.kafka.common.errors.TimeoutException;
import org.junit.jupiter.api.Test;
import org.springframework.kafka.core.KafkaTemplate;

/**
 * 生产者预热：把首次元数据拉取的开销挪到启动期，且失败不能影响启动。
 */
class DomainEventPublisherWarmUpTest {

    private final KafkaTemplate<String, String> kafkaTemplate = mock(KafkaTemplate.class);
    private final DomainEventPublisher publisher =
            new DomainEventPublisher(kafkaTemplate, mock(EventEnvelopeCodec.class));

    @Test
    void warmsUpEveryKnownTopic() {
        publisher.warmUp();

        verify(kafkaTemplate).partitionsFor("yichen-order-created");
        verify(kafkaTemplate).partitionsFor("yichen-payment-succeeded");
    }

    @Test
    void retriesWhenMetadataIsNotReadyYet() {
        // 第一次必超时：producer 刚创建，元数据请求还在路上
        when(kafkaTemplate.partitionsFor(anyString()))
                .thenThrow(new TimeoutException("Topic yichen-order-created not present in metadata after 500 ms."))
                .thenReturn(null);

        publisher.warmUp();

        // 第 1 次超时 → 重试成功（topic 1）；topic 2 一次到位，共 3 次
        verify(kafkaTemplate, times(3)).partitionsFor(anyString());
    }

    @Test
    void doesNotPropagateFailureWhenKafkaIsDown() {
        when(kafkaTemplate.partitionsFor(anyString())).thenThrow(new TimeoutException("kafka is down"));

        // Kafka 起不来时预热会一直失败，但绝不能把应用启动拖垮
        assertThatCode(publisher::warmUp).doesNotThrowAnyException();
    }
}
