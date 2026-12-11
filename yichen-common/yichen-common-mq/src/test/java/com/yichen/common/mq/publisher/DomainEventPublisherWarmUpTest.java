package com.yichen.common.mq.publisher;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatCode;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.timeout;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.common.mq.codec.EventEnvelopeCodec;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import org.apache.kafka.common.errors.TimeoutException;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.springframework.kafka.core.KafkaTemplate;

/**
 * 生产者预热：启动期把元数据拉起来，失败也不能影响启动。
 *
 * <p>关键点是<b>不放弃</b>。旧的同步实现试 3 次就退出，服务比 Kafka 先起来时 producer 永远冷着，
 * Kafka 恢复后第一笔消息照样发不出去——这是"预热了但没用"的典型。改成后台重试后，
 * 这几条用例守的就是"恢复之后还会继续试"。
 */
class DomainEventPublisherWarmUpTest {

    private final KafkaTemplate<String, String> kafkaTemplate = mock(KafkaTemplate.class);
    // 退避压到 20~50ms：真实间隔是 500ms 起翻倍，测试里等不起，但重试逻辑完全一致
    private final DomainEventPublisher publisher =
            new DomainEventPublisher(kafkaTemplate, mock(EventEnvelopeCodec.class), 20, 50);

    @AfterEach
    void tearDown() {
        publisher.shutdown();
    }

    @Test
    void warmsUpEveryKnownTopic() {
        publisher.warmUpAsync();

        verify(kafkaTemplate, timeout(2000)).partitionsFor("yichen-order-created");
        verify(kafkaTemplate, timeout(2000)).partitionsFor("yichen-payment-succeeded");
    }

    /** 启动路径不能被 Kafka 拖住：Kafka 永远不可用时，warmUpAsync 也必须立刻返回 */
    @Test
    void returnsImmediatelyEvenWhenKafkaIsDown() {
        CountDownLatch release = new CountDownLatch(1);
        when(kafkaTemplate.partitionsFor(anyString())).thenAnswer(invocation -> {
            release.await(100, TimeUnit.MILLISECONDS);
            throw new TimeoutException("Topic not present in metadata after 500 ms");
        });

        long start = System.currentTimeMillis();
        publisher.warmUpAsync();
        long elapsed = System.currentTimeMillis() - start;

        assertThat(elapsed).isLessThan(200);
        release.countDown();
    }

    /**
     * 核心用例：前 6 次调用都失败，第 7 次才成功。
     *
     * <p>这里必须超过 6 次才能区分新旧实现：旧的是「每个 topic 试 3 次」，共 6 次调用就放弃；
     * 新的是失败就一直退避重试。只断言"试了 3 次以上"是区分不出来的。
     *
     * <p>第一个 topic 失败就结束本轮，所以一轮只算 1 次调用。
     */
    @Test
    void keepsRetryingUntilKafkaBecomesAvailable() {
        AtomicInteger calls = new AtomicInteger();
        when(kafkaTemplate.partitionsFor(anyString())).thenAnswer(invocation -> {
            if (calls.incrementAndGet() <= 6) {
                throw new TimeoutException("kafka is down");
            }
            return null;
        });

        publisher.warmUpAsync();

        verify(kafkaTemplate, timeout(5000).atLeast(7)).partitionsFor(anyString());
    }

    @Test
    void doesNotPropagateFailureWhenKafkaIsDown() {
        when(kafkaTemplate.partitionsFor(anyString())).thenThrow(new TimeoutException("kafka is down"));

        // Kafka 起不来时预热会一直重试，但绝不能把应用启动拖垮
        assertThatCode(publisher::warmUpAsync).doesNotThrowAnyException();
    }

    /** 重复调用不应该起第二个线程，否则每次刷新都会多一个重试线程 */
    @Test
    void startsOnlyOneWarmUpThread() {
        publisher.warmUpAsync();
        publisher.warmUpAsync();
        publisher.warmUpAsync();

        verify(kafkaTemplate, timeout(2000)).partitionsFor("yichen-order-created");
        // 成功一次就退出，再调也不会重新开始
        verify(kafkaTemplate, times(1)).partitionsFor("yichen-order-created");
    }
}
