package com.yichen.common.mq.config;

import java.util.Collection;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.DisposableBean;
import org.springframework.boot.context.event.ApplicationReadyEvent;
import org.springframework.context.ApplicationListener;
import org.springframework.kafka.config.KafkaListenerEndpointRegistry;
import org.springframework.kafka.listener.MessageListenerContainer;

/**
 * 让消费者的启动不再阻断应用启动。
 *
 * <p>默认情况下 {@code @KafkaListener} 的容器随 {@code SmartLifecycle} 在上下文 refresh
 * 阶段启动，consumer 构造时就要解析 {@code bootstrap.servers}。broker 主机名不可解析
 * （比如 Kafka 容器根本没起、K8s 下 Service 还没端点）会抛
 * {@code ConfigException: No resolvable bootstrap urls}，直接把整个 Spring 上下文拉垮，
 * 应用以退出码 1 退出。
 *
 * <p>但消费只是异步旁路：下单和支付的主线不经过 MQ，没有理由因为 broker 不在而整体不可用。
 * 这里配合 {@code spring.kafka.listener.auto-startup=false}，在应用就绪后再启动容器；
 * 失败只记 warn 并每 {@value #RETRY_INTERVAL_SECONDS} 秒重试，Kafka 恢复后自动接上，
 * 不需要重启服务。
 *
 * <p>用 {@link MessageListenerContainer#start()} 逐个启动而不是 {@code registry.start()}：
 * 后者在部分版本里会跳过 {@code autoStartup=false} 的容器，正好是这里要启动的那批。
 */
public class KafkaConsumerStarter implements ApplicationListener<ApplicationReadyEvent>, DisposableBean {

    private static final Logger log = LoggerFactory.getLogger(KafkaConsumerStarter.class);
    private static final long RETRY_INTERVAL_SECONDS = 10L;

    private final KafkaListenerEndpointRegistry registry;
    private volatile ScheduledExecutorService scheduler;

    public KafkaConsumerStarter(KafkaListenerEndpointRegistry registry) {
        this.registry = registry;
    }

    @Override
    public void onApplicationEvent(ApplicationReadyEvent event) {
        if (tryStart("应用就绪")) {
            return;
        }
        scheduler = Executors.newSingleThreadScheduledExecutor(runnable -> {
            Thread thread = new Thread(runnable, "kafka-consumer-starter");
            thread.setDaemon(true);
            return thread;
        });
        scheduler.scheduleWithFixedDelay(this::retry, RETRY_INTERVAL_SECONDS, RETRY_INTERVAL_SECONDS, TimeUnit.SECONDS);
    }

    private void retry() {
        if (tryStart("定时重试")) {
            shutdown();
        }
    }

    boolean tryStart(String trigger) {
        Collection<MessageListenerContainer> containers = registry.getListenerContainers();
        if (containers.isEmpty()) {
            return true;
        }
        int startedCount = 0;
        RuntimeException firstFailure = null;
        for (MessageListenerContainer container : containers) {
            try {
                container.start();
                if (container.isRunning()) {
                    startedCount++;
                } else if (firstFailure == null) {
                    // 实测过：broker 不可解析时 start() 不一定抛异常，容器只是没进入运行态。
                    // 只看异常会误判成功、把重试线程关掉，消费者就此永久失联。
                    firstFailure = new IllegalStateException("容器未进入运行态");
                }
            } catch (RuntimeException ex) {
                // 失败的容器可能留下半初始化状态，先停掉再等下一轮重建 consumer
                stopQuietly(container);
                if (firstFailure == null) {
                    firstFailure = ex;
                }
            }
        }
        if (firstFailure == null) {
            log.info("Kafka 消费者已启动 trigger={} 容器数={}", trigger, startedCount);
            return true;
        }
        log.warn(
                "Kafka 消费者启动失败，{} 秒后重试 trigger={} 成功={}/{} 原因={}",
                RETRY_INTERVAL_SECONDS,
                trigger,
                startedCount,
                containers.size(),
                firstFailure.toString());
        return false;
    }

    @Override
    public void destroy() {
        shutdown();
    }

    private void stopQuietly(MessageListenerContainer container) {
        try {
            container.stop();
        } catch (RuntimeException ex) {
            log.debug("清理启动失败的消费者容器时出错", ex);
        }
    }

    private void shutdown() {
        ScheduledExecutorService current = scheduler;
        if (current != null) {
            current.shutdownNow();
            scheduler = null;
        }
    }
}
