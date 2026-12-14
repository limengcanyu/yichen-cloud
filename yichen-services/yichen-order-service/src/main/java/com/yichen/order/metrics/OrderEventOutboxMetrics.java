package com.yichen.order.metrics;

import com.yichen.order.service.OrderEventOutboxService;
import io.micrometer.core.instrument.Gauge;
import io.micrometer.core.instrument.MeterRegistry;
import java.util.concurrent.atomic.AtomicLong;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * outbox 积压指标。日志会被刷走，指标不会——Kafka 挂了十分钟，
 * 靠翻日志找"有多少事件没发出去"是不现实的。
 *
 * <p>{@code pending} 大是"暂时发不出去"，会自己恢复；{@code dead} 大是"已经放弃自动重试"，
 * 只能人工 reopen。两个分开看，才知道该等一等还是该动手。
 *
 * <p>定时刷新而不是在 Gauge 里直接 count：Gauge 每次 scrape 求值，等于把两条 count SQL
 * 挂到监控抓取路径上。
 */
@Component
public class OrderEventOutboxMetrics {

    private static final Logger log = LoggerFactory.getLogger(OrderEventOutboxMetrics.class);

    private final OrderEventOutboxService outboxService;
    private final AtomicLong pending = new AtomicLong();
    private final AtomicLong dead = new AtomicLong();

    public OrderEventOutboxMetrics(OrderEventOutboxService outboxService, MeterRegistry registry) {
        this.outboxService = outboxService;
        Gauge.builder("yichen_order_event_outbox_pending", pending, AtomicLong::get)
                .description("还在等投递（或等重试）的订单事件数")
                .register(registry);
        Gauge.builder("yichen_order_event_outbox_dead", dead, AtomicLong::get)
                .description("重试用尽、只能人工处理的订单事件数")
                .register(registry);
    }

    @Scheduled(
            initialDelayString = "${yichen.order.outbox.metrics-initial-delay:20s}",
            fixedDelayString = "${yichen.order.outbox.metrics-interval:30s}")
    public void refresh() {
        try {
            pending.set(outboxService.countByStatus(OrderEventOutboxService.STATUS_PENDING));
            dead.set(outboxService.countByStatus(OrderEventOutboxService.STATUS_DEAD));
        } catch (RuntimeException ex) {
            // 刷新失败保留上一次：清成 0 会让看板显示"一切正常"，比不刷新更糟
            log.warn("outbox 指标刷新失败，保留上一次的值 pending={} dead={}", pending.get(), dead.get(), ex);
        }
    }
}
