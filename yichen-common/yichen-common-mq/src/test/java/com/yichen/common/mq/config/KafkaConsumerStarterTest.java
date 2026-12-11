package com.yichen.common.mq.config;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatCode;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import java.util.List;
import org.junit.jupiter.api.Test;
import org.springframework.boot.context.event.ApplicationReadyEvent;
import org.springframework.kafka.config.KafkaListenerEndpointRegistry;
import org.springframework.kafka.listener.MessageListenerContainer;

/**
 * 消费端延迟启动：broker 不可用时应用要能照常起来，容器启动失败只记日志、不往外抛。
 */
class KafkaConsumerStarterTest {

    private final KafkaListenerEndpointRegistry registry = mock(KafkaListenerEndpointRegistry.class);

    @Test
    void should_report_success_when_all_containers_start() {
        MessageListenerContainer first = mock(MessageListenerContainer.class);
        MessageListenerContainer second = mock(MessageListenerContainer.class);
        when(registry.getListenerContainers()).thenReturn(List.of(first, second));
        when(first.isRunning()).thenReturn(true);
        when(second.isRunning()).thenReturn(true);

        boolean started = new KafkaConsumerStarter(registry).tryStart("test");

        assertThat(started).isTrue();
        verify(first).start();
        verify(second).start();
    }

    @Test
    void should_report_failure_when_any_container_fails_but_still_try_the_rest() {
        MessageListenerContainer broken = mock(MessageListenerContainer.class);
        MessageListenerContainer healthy = mock(MessageListenerContainer.class);
        doThrow(new IllegalStateException("No resolvable bootstrap urls given in bootstrap.servers"))
                .when(broken)
                .start();
        when(registry.getListenerContainers()).thenReturn(List.of(broken, healthy));
        when(healthy.isRunning()).thenReturn(true);

        boolean started = new KafkaConsumerStarter(registry).tryStart("test");

        assertThat(started).isFalse();
        verify(healthy).start();
    }

    @Test
    void should_succeed_immediately_when_service_has_no_listener() {
        when(registry.getListenerContainers()).thenReturn(List.of());

        assertThat(new KafkaConsumerStarter(registry).tryStart("test")).isTrue();
    }

    /**
     * start() 不抛异常、但容器没进入运行态，必须判成失败。
     *
     * <p>这是实测踩到的：broker 主机名解析不了时 start() 静默返回，只看异常会误判成功、
     * 关掉重试线程，消费者从此不再尝试，Kafka 恢复也不会接上。
     */
    @Test
    void should_report_failure_when_container_started_but_not_running() {
        MessageListenerContainer container = mock(MessageListenerContainer.class);
        when(registry.getListenerContainers()).thenReturn(List.of(container));
        when(container.isRunning()).thenReturn(false);

        assertThat(new KafkaConsumerStarter(registry).tryStart("test")).isFalse();
        verify(container).start();
    }

    /** 应用就绪事件里 broker 不可用，不能让异常冒出去把启动流程打断。 */
    @Test
    void should_not_throw_when_broker_unavailable_on_ready() {
        MessageListenerContainer broken = mock(MessageListenerContainer.class);
        doThrow(new IllegalStateException("down")).when(broken).start();
        when(registry.getListenerContainers()).thenReturn(List.of(broken));
        ApplicationReadyEvent event = mock(ApplicationReadyEvent.class);
        KafkaConsumerStarter starter = new KafkaConsumerStarter(registry);

        assertThatCode(() -> starter.onApplicationEvent(event)).doesNotThrowAnyException();
        assertThatCode(starter::destroy).doesNotThrowAnyException();
    }
}
