package com.yichen.order.metrics;

import com.yichen.order.service.OrderPersistService;
import io.micrometer.core.instrument.Gauge;
import io.micrometer.core.instrument.MeterRegistry;
import java.util.concurrent.atomic.AtomicInteger;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * 库存回补积压指标。
 *
 * <p>第六十五到七十轮把"毒单"做成了可查（清单接口）可救（reopen），但清单只有人主动去拉才有用。
 * 这里把数量变成 Prometheus 能抓的数值，由规则负责喊人——日志会被刷走，指标不会。
 *
 * <p>用定时刷新 + AtomicInteger，而不是在 Gauge 里直接查库：Gauge 会在每次 scrape 时求值，
 * 等于把数据库查询挂到监控抓取路径上，抓取一密集就把慢查询引进来了。
 *
 * <p>两个指标分开：{@code pending} 是还能自动重试的，{@code stuck} 是重试到顶、只能人工的。
 * 只看总数分不清"系统还在自愈"和"已经有单卡死了"。
 */
@Component
public class StockReleaseMetrics {

    private static final Logger log = LoggerFactory.getLogger(StockReleaseMetrics.class);

    /** 与 OrderTimeoutCloseJob.MAX_RELEASE_ATTEMPTS 保持一致；超出后不再自动重试 */
    private static final int MAX_ATTEMPTS = 5;

    /** 指标只关心"有没有、大概多少"，1000 的窗口足够，避免一次拉全表 */
    private static final int LIMIT = 1000;

    private final OrderPersistService persistService;
    private final AtomicInteger pending = new AtomicInteger();
    private final AtomicInteger stuck = new AtomicInteger();

    public StockReleaseMetrics(OrderPersistService persistService, MeterRegistry registry) {
        this.persistService = persistService;
        Gauge.builder("yichen_order_stock_release_pending", pending, AtomicInteger::get)
                .description("待回补库存、仍会自动重试的已取消订单数")
                .register(registry);
        Gauge.builder("yichen_order_stock_release_stuck", stuck, AtomicInteger::get)
                .description("库存回补重试到顶（attempts >= 5）、只能人工处理的订单数")
                .register(registry);
    }

    @Scheduled(
            initialDelayString = "${yichen.order.stock-release.metrics-initial-delay:20s}",
            fixedDelayString = "${yichen.order.stock-release.metrics-interval:30s}")
    public void refresh() {
        try {
            pending.set(
                    persistService.findStockReleasePending(MAX_ATTEMPTS, LIMIT).size());
            stuck.set(persistService.findStockReleaseStuck(MAX_ATTEMPTS, LIMIT).size());
        } catch (RuntimeException ex) {
            // 刷新失败保留上一次的值：清成 0 会让看板显示"一切正常"，比不刷新更糟
            log.warn("库存回补指标刷新失败，保留上一次的值 pending={} stuck={}", pending.get(), stuck.get(), ex);
        }
    }
}
