package com.yichen.order.support;

import static org.assertj.core.api.Assertions.assertThat;

import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;

/**
 * 投递器的三条底线：任务会真的跑、任务抛异常不传染给调用方、队列满时丢弃并计数。
 *
 * <p>它是下单主流程的调用方，所以"永不抛异常"是硬约束——这里用最粗的方式钉住：
 * 让任务一直阻塞把 2 个 worker 占死，再灌队列，直到出现拒绝。
 */
class OrderEventDispatcherTest {

    private final SimpleMeterRegistry registry = new SimpleMeterRegistry();
    private final OrderEventDispatcher dispatcher = new OrderEventDispatcher(registry);

    @AfterEach
    void tearDown() {
        dispatcher.shutdown();
    }

    @Test
    void should_run_dispatched_task() throws InterruptedException {
        CountDownLatch done = new CountDownLatch(1);

        dispatcher.dispatch(done::countDown);

        assertThat(done.await(5, TimeUnit.SECONDS)).isTrue();
    }

    @Test
    void should_count_failure_without_propagating() throws InterruptedException {
        CountDownLatch done = new CountDownLatch(1);

        // 调用方这边不能炸：dispatch 立即返回，异常在 worker 线程里被吃掉并计数
        dispatcher.dispatch(() -> {
            done.countDown();
            throw new IllegalStateException("kafka 挂了");
        });

        assertThat(done.await(5, TimeUnit.SECONDS)).isTrue();
        waitUntil(
                () -> registry.get("yichen_order_event_failed_total").counter().count() == 1.0);
        assertThat(registry.get("yichen_order_event_failed_total").counter().count())
                .isEqualTo(1.0);
    }

    @Test
    void should_drop_and_count_when_queue_is_full() {
        CountDownLatch hold = new CountDownLatch(1);
        AtomicInteger rejectedBefore = new AtomicInteger();

        // 2 个 worker 全被占住，队列 256 个坑位也会被填满，之后每一条都该是拒绝
        for (int i = 0; i < 2; i++) {
            dispatcher.dispatch(() -> await(hold));
        }
        for (int i = 0; i < 600 && rejectedCount() == 0; i++) {
            dispatcher.dispatch(() -> {});
        }
        rejectedBefore.set((int) rejectedCount());
        hold.countDown();

        assertThat(rejectedBefore.get()).isGreaterThan(0);
        assertThat(registry.get("yichen_order_event_queue_size").gauge().value())
                .isLessThanOrEqualTo(256.0);
    }

    @Test
    void should_reject_after_shutdown() {
        dispatcher.shutdown();

        dispatcher.dispatch(() -> {});

        assertThat(rejectedCount()).isEqualTo(1.0);
    }

    private double rejectedCount() {
        return registry.get("yichen_order_event_rejected_total").counter().count();
    }

    private static void await(CountDownLatch latch) {
        try {
            latch.await(10, TimeUnit.SECONDS);
        } catch (InterruptedException ex) {
            Thread.currentThread().interrupt();
        }
    }

    private static void waitUntil(java.util.function.BooleanSupplier condition) {
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(5);
        while (System.nanoTime() < deadline) {
            if (condition.getAsBoolean()) {
                return;
            }
            try {
                Thread.sleep(20);
            } catch (InterruptedException ex) {
                Thread.currentThread().interrupt();
                return;
            }
        }
    }
}
