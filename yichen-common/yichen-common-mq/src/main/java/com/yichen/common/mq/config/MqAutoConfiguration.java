package com.yichen.common.mq.config;

import com.yichen.common.mq.codec.EventEnvelopeCodec;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import org.springframework.boot.autoconfigure.AutoConfiguration;
import org.springframework.boot.autoconfigure.condition.ConditionalOnClass;
import org.springframework.boot.autoconfigure.condition.ConditionalOnMissingBean;
import org.springframework.context.annotation.Bean;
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
    public DomainEventPublisher domainEventPublisher(KafkaTemplate<String, String> kafkaTemplate,
                                                     EventEnvelopeCodec eventEnvelopeCodec) {
        return new DomainEventPublisher(kafkaTemplate, eventEnvelopeCodec);
    }
}