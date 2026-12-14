package com.yichen.common.mq.publisher;

import com.yichen.common.mq.codec.EventEnvelopeCodec;
import com.yichen.common.mq.event.EventEnvelope;
import com.yichen.common.mq.event.KafkaTopics;
import jakarta.annotation.PreDestroy;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicBoolean;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.kafka.core.KafkaTemplate;
import org.springframework.kafka.support.SendResult;

/**
 * 事件发布器。统一 key = bizKey，保证同一业务主体的事件进入同一分区、顺序消费。
 */
public class DomainEventPublisher {

    private static final Logger log = LoggerFactory.getLogger(DomainEventPublisher.class);

    /** 预热要覆盖的 topic：发事件的两条链路 */
    private static final String[] WARM_UP_TOPICS = {KafkaTopics.ORDER_CREATED, KafkaTopics.PAYMENT_SUCCEEDED};

    /** 首次重试间隔，之后每次翻倍，封顶 {@link #WARMUP_MAX_PAUSE_MS} */
    private static final long WARMUP_INITIAL_PAUSE_MS = 500;

    private static final long WARMUP_MAX_PAUSE_MS = 10_000;

    private final KafkaTemplate<String, String> kafkaTemplate;
    private final EventEnvelopeCodec codec;
    private final long warmUpInitialPauseMs;
    private final long warmUpMaxPauseMs;
    private final AtomicBoolean warmUpStarted = new AtomicBoolean(false);

    private volatile Thread warmUpThread;

    public DomainEventPublisher(KafkaTemplate<String, String> kafkaTemplate, EventEnvelopeCodec codec) {
        this(kafkaTemplate, codec, WARMUP_INITIAL_PAUSE_MS, WARMUP_MAX_PAUSE_MS);
    }

    /** 包级可见：退避间隔可注入，测试里不必真等十几秒 */
    DomainEventPublisher(
            KafkaTemplate<String, String> kafkaTemplate,
            EventEnvelopeCodec codec,
            long warmUpInitialPauseMs,
            long warmUpMaxPauseMs) {
        this.kafkaTemplate = kafkaTemplate;
        this.codec = codec;
        this.warmUpInitialPauseMs = warmUpInitialPauseMs;
        this.warmUpMaxPauseMs = warmUpMaxPauseMs;
    }

    /**
     * 后台预热生产者，立刻返回，不占用启动路径。
     *
     * <p>{@link KafkaTemplate} 是懒初始化的：第一笔业务消息才去建连接、拉元数据。而
     * {@code max.block.ms} 配的是 500ms（为了让 Kafka 挂掉时别拖慢主流程），首次拉元数据经常超这个时间，
     * 于是「服务重启后的第一笔支付」事件会发失败，订单停在 PENDING_PAYMENT 等对账补。
     *
     * <p>以前的实现是启动时同步试 3 次（共约 3 秒）就放弃。问题是<b>Kafka 恢复之后没人再试</b>：
     * 服务比 Kafka 先起来时预热必然全失败，producer 一直冷着，等 Kafka 好了第一笔消息照样丢。
     * 现在改成后台线程一直重试到成功，Kafka 什么时候可用，producer 什么时候变热。
     */
    public void warmUpAsync() {
        if (!warmUpStarted.compareAndSet(false, true)) {
            return;
        }
        Thread thread = new Thread(this::warmUpUntilReady, "yichen-kafka-warmup");
        thread.setDaemon(true);
        warmUpThread = thread;
        thread.start();
    }

    private void warmUpUntilReady() {
        long startedAt = System.currentTimeMillis();
        long pause = warmUpInitialPauseMs;
        int attempt = 0;
        boolean warned = false;
        while (!Thread.currentThread().isInterrupted()) {
            attempt++;
            try {
                for (String topic : WARM_UP_TOPICS) {
                    kafkaTemplate.partitionsFor(topic);
                }
                log.info(
                        "Kafka 生产者预热成功 耗时={}ms 尝试={}次{}",
                        System.currentTimeMillis() - startedAt,
                        attempt,
                        warned ? "（期间 Kafka 曾不可用）" : "");
                return;
            } catch (RuntimeException ex) {
                if (!warned) {
                    warned = true;
                    // 只 warn 一次：Kafka 长时间不可用时，每 10 秒刷一条 warn 会把日志淹掉
                    log.warn("Kafka 生产者预热失败，转为后台退避重试（不影响启动，也不影响下单）topic={}", WARM_UP_TOPICS[0], ex);
                } else {
                    log.debug("Kafka 生产者预热仍未就绪 尝试={} 下次间隔={}ms", attempt, pause);
                }
            }
            try {
                Thread.sleep(pause);
            } catch (InterruptedException ie) {
                Thread.currentThread().interrupt();
                return;
            }
            pause = Math.min(pause * 2, warmUpMaxPauseMs);
        }
    }

    /** 上下文关闭时停掉后台线程，避免容器重启期间线程残留 */
    @PreDestroy
    public void shutdown() {
        Thread thread = warmUpThread;
        if (thread != null) {
            thread.interrupt();
        }
    }

    /**
     * 同步发送并等 broker 确认，给事务性 outbox 的中继用。
     *
     * <p>必须同步：中继要靠返回值决定"标记 SENT 还是记一次失败"，而
     * {@link #publish(String, EventEnvelope)} 是 fire-and-forget，回调到达时
     * 这一轮早就跑完了，标记就成了拍脑袋。
     *
     * <p>{@code timeoutMillis} 覆盖"send() 自己按 max.block.ms 阻塞"之后的等待，
     * 两者叠加才是这条事件最坏占用的时间——中继是定时任务，卡住会耽误后面的事件。
     *
     * <p>失败只打日志、返回 false，不抛异常：调用方是批量中继，一条失败不能让整批停摆。
     */
    public boolean publishRaw(String topic, String bizKey, String message, long timeoutMillis) {
        try {
            kafkaTemplate.send(topic, bizKey, message).get(Math.max(timeoutMillis, 1), TimeUnit.MILLISECONDS);
            return true;
        } catch (InterruptedException ex) {
            Thread.currentThread().interrupt();
            return false;
        } catch (ExecutionException | TimeoutException | RuntimeException ex) {
            // 文案保持「事件发送失败」，脚本的反向证据一直认这个说法
            log.warn("事件发送失败 topic={} bizKey={}（由 outbox 中继重试）", topic, bizKey, ex);
            return false;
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
