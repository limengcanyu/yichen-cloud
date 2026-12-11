package com.yichen.common.mq.config;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import java.util.concurrent.CompletableFuture;
import org.apache.kafka.clients.consumer.Consumer;
import org.apache.kafka.clients.consumer.ConsumerRecord;
import org.apache.kafka.clients.producer.ProducerRecord;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.boot.autoconfigure.AutoConfigurations;
import org.springframework.boot.test.context.runner.ApplicationContextRunner;
import org.springframework.kafka.config.KafkaListenerEndpointRegistry;
import org.springframework.kafka.core.KafkaTemplate;
import org.springframework.kafka.listener.DefaultErrorHandler;
import org.springframework.kafka.listener.MessageListenerContainer;
import org.springframework.util.backoff.FixedBackOff;
import tools.jackson.databind.ObjectMapper;

/**
 * 消费失败策略必须在公共模块自动装配上。
 *
 * <p>这条链路的失效是静默的：没有错误处理器时 Spring Kafka 重试 9 次后直接把消息丢掉，
 * 业务侧只表现为"销量少算了"。第三十三轮给 product 接了 ORDER_CREATED 消费者，
 * 但错误处理器当时只写在 order 里，product 一直是裸奔的。
 */
class MqAutoConfigurationErrorHandlerTest {

    @SuppressWarnings("unchecked")
    private final ApplicationContextRunner runner = new ApplicationContextRunner()
            .withConfiguration(AutoConfigurations.of(MqAutoConfiguration.class))
            .withBean(ObjectMapper.class, () -> mock(ObjectMapper.class))
            .withBean(KafkaTemplate.class, () -> mock(KafkaTemplate.class))
            .withBean(KafkaListenerEndpointRegistry.class, () -> mock(KafkaListenerEndpointRegistry.class));

    @Test
    @DisplayName("重试 2 次仍失败 → 投到 <topic>.DLT，而不是默认的 -dlt 后缀")
    void sendsFailedRecordToDotDltTopic() {
        runner.run(ctx -> {
            KafkaTemplate<String, String> template = ctx.getBean(KafkaTemplate.class);
            when(template.send(any(ProducerRecord.class))).thenReturn(CompletableFuture.completedFuture(null));

            DefaultErrorHandler handler = ctx.getBean(DefaultErrorHandler.class);
            ConsumerRecord<String, String> record =
                    new ConsumerRecord<>("yichen-payment-succeeded", 0, 7L, "order-1", "{坏消息");
            @SuppressWarnings("unchecked")
            Consumer<Object, Object> consumer = mock(Consumer.class);
            MessageListenerContainer container = mock(MessageListenerContainer.class);
            for (int i = 0; i < 3; i++) {
                handler.handleOne(new RuntimeException("解析失败"), record, consumer, container);
            }

            ArgumentCaptor<ProducerRecord> captor = ArgumentCaptor.forClass(ProducerRecord.class);
            verify(template).send(captor.capture());
            // replay-dlt.sh 读的就是这个后缀，两边必须一致，否则脚本读到空还显示 PASS
            assertThat(captor.getValue().topic()).isEqualTo("yichen-payment-succeeded.DLT");
        });
    }

    @Test
    @DisplayName("服务自己定义了错误处理器时不覆盖")
    void respectsCustomHandler() {
        DefaultErrorHandler custom = new DefaultErrorHandler(new FixedBackOff(500L, 5L));
        runner.withBean("customErrorHandler", DefaultErrorHandler.class, () -> custom)
                .run(ctx -> assertThat(ctx.getBean(DefaultErrorHandler.class)).isSameAs(custom));
    }
}
