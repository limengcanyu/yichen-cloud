package com.yichen.common.mq.config;

import com.yichen.common.mq.codec.EventEnvelopeCodec;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import org.apache.kafka.common.TopicPartition;
import org.springframework.boot.ApplicationRunner;
import org.springframework.boot.autoconfigure.AutoConfiguration;
import org.springframework.boot.autoconfigure.condition.ConditionalOnClass;
import org.springframework.boot.autoconfigure.condition.ConditionalOnMissingBean;
import org.springframework.context.annotation.Bean;
import org.springframework.kafka.KafkaException;
import org.springframework.kafka.config.KafkaListenerEndpointRegistry;
import org.springframework.kafka.core.KafkaTemplate;
import org.springframework.kafka.listener.DeadLetterPublishingRecoverer;
import org.springframework.kafka.listener.DefaultErrorHandler;
import org.springframework.util.backoff.FixedBackOff;
import tools.jackson.databind.ObjectMapper;

@AutoConfiguration
@ConditionalOnClass(KafkaTemplate.class)
public class MqAutoConfiguration {

    private static final long RETRY_INTERVAL_MS = 1000L;
    private static final long MAX_RETRIES = 2L;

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
     * 消费失败策略：固定间隔重试 2 次（总 3 次），仍失败就投递到 {@code <topic>.DLT}。
     *
     * <p>不配置时 Spring Kafka 默认重试 9 次后直接跳过，消息静默消失、只能翻日志找。
     * 放在公共模块而不是各服务自己写：漏配一个服务，那个服务的事件就变成"丢了没人知道"，
     * 而且症状是业务数据少算，不会报错。
     */
    @Bean
    @ConditionalOnMissingBean
    public DefaultErrorHandler kafkaErrorHandler(KafkaTemplate<String, String> kafkaTemplate) {
        // 必须显式给 topic 命名规则：DeadLetterPublishingRecoverer 默认后缀是「-dlt」，
        // 而 replay-dlt.sh 和文档约定的都是「<topic>.DLT」。不写这一行，消息会进
        // yichen-payment-succeeded-dlt，脚本去读 .DLT 永远读到空——而且脚本会打印
        // 「没有待重放的消息」正常退出，看起来像"没有失败过"。
        DeadLetterPublishingRecoverer recoverer = new DeadLetterPublishingRecoverer(
                kafkaTemplate, (record, ex) -> new TopicPartition(record.topic() + ".DLT", record.partition()));
        DefaultErrorHandler handler =
                new DefaultErrorHandler(recoverer, new FixedBackOff(RETRY_INTERVAL_MS, MAX_RETRIES));
        handler.setLogLevel(KafkaException.Level.ERROR);
        return handler;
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
