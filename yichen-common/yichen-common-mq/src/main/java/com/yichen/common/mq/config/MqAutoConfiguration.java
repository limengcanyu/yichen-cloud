package com.yichen.common.mq.config;

import com.yichen.common.mq.codec.EventEnvelopeCodec;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import org.springframework.boot.ApplicationRunner;
import org.springframework.boot.autoconfigure.AutoConfiguration;
import org.springframework.boot.autoconfigure.condition.ConditionalOnClass;
import org.springframework.boot.autoconfigure.condition.ConditionalOnMissingBean;
import org.springframework.context.annotation.Bean;
import org.springframework.kafka.config.KafkaListenerEndpointRegistry;
import org.springframework.kafka.core.KafkaTemplate;
import tools.jackson.databind.ObjectMapper;

@AutoConfiguration
@ConditionalOnClass(KafkaTemplate.class)
public class MqAutoConfiguration {

    @Bean
    @ConditionalOnMissingBean
    public EventEnvelopeCodec eventEnvelopeCodec(ObjectMapper objectMapper) {
        return new EventEnvelopeCodec(objectMapper);
    }

    @Bean
    @ConditionalOnMissingBean
    public DomainEventPublisher domainEventPublisher(
            KafkaTemplate<String, String> kafkaTemplate, EventEnvelopeCodec eventEnvelopeCodec) {
        return new DomainEventPublisher(kafkaTemplate, eventEnvelopeCodec);
    }

    /**
     * 启动完成后预热生产者。放在 ApplicationRunner 里而不是构造期，是为了等整个上下文就绪。
     *
     * <p>预热是异步的：立刻返回，后台线程退避重试直到 Kafka 可用。以前是同步试 3 次就放弃，
     * 服务比 Kafka 先起来时 producer 会一直冷着，恢复后第一笔消息仍然失败。
     */
    @Bean
    @ConditionalOnMissingBean
    public ApplicationRunner kafkaProducerWarmUp(DomainEventPublisher publisher) {
        return args -> publisher.warmUpAsync();
    }

    /**
     * 消费端延迟启动：配合 {@code spring.kafka.listener.auto-startup=false}，
     * 避免 broker 不可解析时把应用启动拉垮。没有监听容器时是个空操作。
     */
    @Bean
    @ConditionalOnMissingBean
    public KafkaConsumerStarter kafkaConsumerStarter(KafkaListenerEndpointRegistry registry) {
        return new KafkaConsumerStarter(registry);
    }
}
