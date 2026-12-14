package com.yichen.order.support;

import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.Gauge;
import io.micrometer.core.instrument.MeterRegistry;
import jakarta.annotation.PreDestroy;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Component;

/**
 * 下单事件（{@code ORDER_CREATED}）的异步投递器。
 *
 * <p>{@code KafkaTemplate.send()} 不是"踢一脚就走"：拿不到 broker 元数据时它会按
 * {@code max.block.ms} 阻塞调用线程。正常配 500ms 看不出来，一旦有人为了"别丢消息"
 * 把它调到 60 秒，下单请求就被拖到 60 秒——网关 15 秒先返回 504，而 order 还在后台
 * 把单做完、库存照扣。**消息发不发得出去，本来就不该决定用户能不能下单**：
 * 这单只要落库成功，事件丢了顶多是商品销量少算，product 侧对账能补，用户的钱和货不受影响。
 *
 * <p>所以把发送挪出请求线程：{@link #dispatch(Runnable)} 只做一次入队，入队失败也不抛给调用方。
 *
 * <p>三个刻意的取舍：
 *
 * <ul>
 *   <li><b>队列有界 + AbortPolicy</b>：不用 {@code CallerRunsPolicy}——那等于把任务又扔回请求线程，
 *       绕了一圈回到原来的问题。队列满了就丢事件、记 error、计数，让监控喊人。
 *   <li><b>只 2 个线程</b>：Kafka 真的卡住时，2 个线程足以证明"发不出去"，再多只是堆积更多内存。
 *   <li><b>关停时等 5 秒</b>：滚动发布时别把队列里的事件直接扔掉；等不到就打 warn 说明丢了几条。
 * </ul>
 */
@Component
public class OrderEventDispatcher {

    private static final Logger log = LoggerFactory.getLogger(OrderEventDispatcher.class);

    /** 2 线程够用：下单 QPS 远低于此，真正的瓶颈在 Kafka 而不是这里 */
    private static final int WORKERS = 2;

    /** 有界队列：宁可丢事件也不要 OOM，丢的事件有日志和指标兜底 */
    private static final int CAPACITY = 256;

    private static final long SHUTDOWN_WAIT_SECONDS = 5;

    private final ThreadPoolExecutor executor;
    private final Counter rejected;
    private final Counter failed;

    public OrderEventDispatcher(MeterRegistry registry) {
        AtomicInteger seq = new AtomicInteger();
        this.executor = new ThreadPoolExecutor(
                WORKERS,
                WORKERS,
                0L,
                TimeUnit.MILLISECONDS,
                new ArrayBlockingQueue<>(CAPACITY),
                runnable -> {
                    Thread thread = new Thread(runnable, "yichen-order-event-" + seq.incrementAndGet());
                    thread.setDaemon(true);
                    return thread;
                },
                new ThreadPoolExecutor.AbortPolicy());
        this.rejected = Counter.builder("yichen_order_event_rejected_total")
                .description("下单事件因投递队列满被丢弃的次数")
                .register(registry);
        this.failed = Counter.builder("yichen_order_event_failed_total")
                .description("下单事件投递任务内部抛异常的次数（多半是 Kafka 不可用）")
                .register(registry);
        Gauge.builder("yichen_order_event_queue_size", executor, e -> e.getQueue()
                        .size())
                .description("下单事件投递队列里排队等待的任务数")
                .register(registry);
    }

    /** 投递一条下单事件。永不抛异常：调用方是下单主流程，不能因为发消息失败而让单失败 */
    public void dispatch(Runnable task) {
        try {
            executor.execute(() -> {
                try {
                    task.run();
                } catch (RuntimeException ex) {
                    failed.increment();
                    log.error("下单事件投递失败（不影响已落库的订单）", ex);
                }
            });
        } catch (RejectedExecutionException ex) {
            rejected.increment();
            log.error("下单事件投递队列已满，本条事件被丢弃 queue={}", executor.getQueue().size());
        }
    }

    @PreDestroy
    public void shutdown() {
        executor.shutdown();
        try {
            if (!executor.awaitTermination(SHUTDOWN_WAIT_SECONDS, TimeUnit.SECONDS)) {
                int dropped = executor.shutdownNow().size();
                log.warn("下单事件投递器关停时仍有 {} 条事件未发出", dropped);
            }
        } catch (InterruptedException ex) {
            Thread.currentThread().interrupt();
            log.warn("下单事件投递器关停被中断，队列剩余 {}", executor.getQueue().size());
        }
    }
}
