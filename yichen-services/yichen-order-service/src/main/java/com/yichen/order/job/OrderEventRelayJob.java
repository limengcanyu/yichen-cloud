package com.yichen.order.job;

import com.yichen.common.mq.publisher.DomainEventPublisher;
import com.yichen.order.entity.OrderEventOutboxEntity;
import com.yichen.order.service.OrderEventOutboxService;
import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.MeterRegistry;
import java.time.LocalDateTime;
import java.util.List;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * 订单事件中继：把 {@code t_order_event_outbox} 里的 PENDING 行投到 Kafka。
 *
 * <p>它是"事件一定会发出去"的执行者。落单和事件写在同一事务里，所以只要单在，事件就在表里；
 * 中继失败只会让事件晚一点——不再有"队列满了就丢"这条路。
 *
 * <p>几个刻意的选择：
 *
 * <ul>
 *   <li><b>同步等确认</b>：{@link DomainEventPublisher#publishRaw} 会等 broker ack 才返回 true。
 *       没有确认就没法判断"该标 SENT 还是该记一次失败"，异步发等于拍脑袋标记。
 *   <li><b>一条失败不中断整批</b>：第 3 条发不出去时，第 4 条照样要试——否则一条毒消息会堵住后面所有单。
 *   <li><b>指数退避 + 封顶</b>：2、4、8、16、32 秒，最长 5 分钟，重试 5 次后转 DEAD 交给人工。
 *       不退避的话，Kafka 挂 10 分钟就能把 attempts 刷到上限，恢复后反而要人工重开。
 *   <li><b>只捞批量不扫全表</b>：`idx_due(status, next_retry_time, id)` 撑着，
 *       过期的行哪怕堆到几十万也不会拖慢一轮。
 * </ul>
 */
@Component
@ConditionalOnProperty(prefix = "yichen.order.outbox", name = "enabled", havingValue = "true", matchIfMissing = true)
public class OrderEventRelayJob {

    private static final Logger log = LoggerFactory.getLogger(OrderEventRelayJob.class);

    /** 每批条数：一轮 3 批就是 300 条，够追上常见的短时积压 */
    private static final int BATCH_SIZE = 100;

    /** 一轮最多跑几批，防止某一轮把调度线程占太久 */
    private static final int MAX_BATCHES_PER_RUN = 3;

    /** 重试到第 5 次还发不出去就转 DEAD，等人来看——和库存回补、退款是同一套阈值 */
    private static final int MAX_ATTEMPTS = 5;

    /** 单条发送的等待上限，覆盖 send() 内部的 max.block.ms 之后的部分 */
    private static final long SEND_TIMEOUT_MILLIS = 3_000L;

    /** 退避封顶 5 分钟：Kafka 长时间不可用时，别把 attempts 白刷掉 */
    private static final long MAX_BACKOFF_SECONDS = 300L;

    private final OrderEventOutboxService outboxService;
    private final DomainEventPublisher publisher;
    private final Counter sent;
    private final Counter failed;

    public OrderEventRelayJob(
            OrderEventOutboxService outboxService, DomainEventPublisher publisher, MeterRegistry registry) {
        this.outboxService = outboxService;
        this.publisher = publisher;
        this.sent = Counter.builder("yichen_order_event_outbox_sent_total")
                .description("outbox 中继成功投递的订单事件数")
                .register(registry);
        this.failed = Counter.builder("yichen_order_event_outbox_failed_total")
                .description("outbox 中继投递失败的次数（含重试）")
                .register(registry);
    }

    @Scheduled(
            initialDelayString = "${yichen.order.outbox.relay-initial-delay:20s}",
            fixedDelayString = "${yichen.order.outbox.relay-interval:2s}")
    public void relay() {
        for (int batch = 0; batch < MAX_BATCHES_PER_RUN; batch++) {
            List<OrderEventOutboxEntity> due = outboxService.findDue(BATCH_SIZE);
            if (due.isEmpty()) {
                return;
            }
            due.forEach(this::deliver);
            if (due.size() < BATCH_SIZE) {
                return;
            }
        }
    }

    private void deliver(OrderEventOutboxEntity event) {
        boolean delivered =
                publisher.publishRaw(event.getTopic(), event.getBizKey(), event.getPayload(), SEND_TIMEOUT_MILLIS);
        if (delivered) {
            if (outboxService.markSent(event.getId())) {
                sent.increment();
            }
            return;
        }
        failed.increment();
        int attempts = (event.getAttempts() == null ? 0 : event.getAttempts()) + 1;
        boolean dead = attempts >= MAX_ATTEMPTS;
        LocalDateTime nextRetry = LocalDateTime.now().plusSeconds(backoffSeconds(attempts));
        String error = "第 " + attempts + " 次投递失败（Kafka 不可达或确认超时）";
        outboxService.markFailed(event.getId(), attempts, nextRetry, error, dead);
        if (dead) {
            log.error(
                    "订单事件投递次数用尽转人工 eventId={} orderNo={} attempts={}", event.getEventId(), event.getBizKey(), attempts);
        } else {
            log.warn(
                    "订单事件将重试 eventId={} orderNo={} attempts={} 下次={}",
                    event.getEventId(),
                    event.getBizKey(),
                    attempts,
                    nextRetry);
        }
    }

    /** 2、4、8、16、32… 秒，封顶 5 分钟 */
    static long backoffSeconds(int attempts) {
        long seconds = 1L << Math.min(attempts, 10);
        return Math.min(seconds, MAX_BACKOFF_SECONDS);
    }
}
