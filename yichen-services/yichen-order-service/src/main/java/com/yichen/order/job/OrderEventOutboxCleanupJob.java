package com.yichen.order.job;

import com.yichen.order.service.OrderEventOutboxService;
import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.MeterRegistry;
import java.time.Duration;
import java.time.LocalDateTime;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.boot.convert.DurationStyle;
import org.springframework.core.env.Environment;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * 清理 outbox 里过期的已投递事件。
 *
 * <p>第七十六轮把事件改成"同事务写表 + 中继补投"之后，每下一单就会多一行；SENT 的行只在排查、
 * 重放时有用，超过保留期留着只是负担。这里按保留期删 SENT，**绝不动 PENDING / DEAD**：
 * 前者还没发出去，后者等人工重开，删掉就等于真丢事件。
 *
 * <p>几个刻意的选择：
 *
 * <ul>
 *   <li><b>分批 + 单轮预算</b>：积压几十万行时一条 {@code DELETE ... LIMIT 1000} 走索引删，
 *       不会长时间持锁；单轮最多跑几批、20 秒，剩下的留给下一轮。
 *   <li><b>保留期从 {@link Environment} 现读</b>：和下单预算一样，改 Nacos 不用重启；
 *       读不到就用默认 7 天——这条任务的价值是"别让表无限长"，不该因为配置写错就不跑。
 *   <li><b>删不动不算错</b>：批量删除失败只记 warn 并结束本轮，避免一个坏批次把调度线程占住。
 * </ul>
 */
@Component
@ConditionalOnProperty(prefix = "yichen.order.outbox", name = "enabled", havingValue = "true", matchIfMissing = true)
public class OrderEventOutboxCleanupJob {

    private static final Logger log = LoggerFactory.getLogger(OrderEventOutboxCleanupJob.class);

    /** 一批删多少：1000 行大约几十毫秒，够快也不会长时间持锁 */
    static final int BATCH_SIZE = 1000;

    /** 单轮最多跑几批，防止积压极大时把调度线程占太久 */
    static final int MAX_BATCHES_PER_RUN = 5;

    /** 单轮时间预算：留出余量给同一条调度线程上的其它任务 */
    static final long MAX_DURATION_MILLIS = 20_000L;

    /** 保留期默认 7 天：够排查一轮故障，又不至于把表撑大 */
    static final Duration DEFAULT_RETENTION = Duration.ofDays(7);

    static final String RETENTION_PROPERTY = "yichen.order.outbox.retention";

    private final OrderEventOutboxService outboxService;
    private final Environment environment;
    private final Counter cleaned;

    public OrderEventOutboxCleanupJob(
            OrderEventOutboxService outboxService, Environment environment, MeterRegistry registry) {
        this.outboxService = outboxService;
        this.environment = environment;
        this.cleaned = Counter.builder("yichen_order_event_outbox_cleaned_total")
                .description("outbox 清理掉的过期已投递事件数")
                .register(registry);
    }

    @Scheduled(
            initialDelayString = "${yichen.order.outbox.cleanup-initial-delay:90s}",
            fixedDelayString = "${yichen.order.outbox.cleanup-interval:10m}")
    public void cleanup() {
        runCleanup(retention(), MAX_BATCHES_PER_RUN);
    }

    /** 给内部接口用：按当前保留期跑一轮，返回删掉的行数 */
    public int cleanupNow(int maxBatches) {
        return runCleanup(retention(), maxBatches);
    }

    /**
     * 跑一轮清理，返回删掉的行数。
     *
     * <p>单独抽出来是为了给内部接口用：定时任务 10 分钟一轮，验证脚本等不起。
     *
     * @param maxBatches 本轮最多跑几批，小于 1 时按 1 处理
     */
    public int runCleanup(Duration retention, int maxBatches) {
        LocalDateTime cutoff = LocalDateTime.now().minus(retention);
        int total = 0;
        int batches = Math.max(1, maxBatches);
        long deadline = System.currentTimeMillis() + MAX_DURATION_MILLIS;
        for (int batch = 0; batch < batches; batch++) {
            int deleted;
            try {
                deleted = outboxService.deleteSentBefore(cutoff, BATCH_SIZE);
            } catch (RuntimeException ex) {
                // 删不动不是业务错误：保留期还在，下一轮再来，别把调度线程占住
                log.warn("outbox 清理失败，本轮提前结束 cutoff={} 已删={}", cutoff, total, ex);
                break;
            }
            total += deleted;
            if (deleted < BATCH_SIZE) {
                break;
            }
            if (System.currentTimeMillis() >= deadline) {
                log.warn("outbox 清理超出单轮预算，剩余留给下一轮 cutoff={} 已删={}", cutoff, total);
                break;
            }
        }
        if (total > 0) {
            cleaned.increment(total);
            log.info("outbox 清理完成 cutoff={} 已删={}", cutoff, total);
        }
        return total;
    }

    /**
     * 保留期每次现读：Nacos 改了立刻生效，读不到或写错就退回默认值。
     *
     * <p>用 {@link DurationStyle#detectAndParse} 而不是 {@code getProperty(name, Duration.class)}：
     * 后者依赖容器里注册的转换器，脱离 Boot 的环境（比如单测）会直接抛
     * {@code ConverterNotFoundException}——一条"清理旧数据"的任务不该有这个前提。
     */
    Duration retention() {
        String raw = environment.getProperty(RETENTION_PROPERTY);
        if (raw == null || raw.isBlank()) {
            return DEFAULT_RETENTION;
        }
        try {
            Duration parsed = DurationStyle.detectAndParse(raw);
            if (parsed.isNegative() || parsed.isZero()) {
                log.warn("保留期配置非法，按默认 {} 处理 value={}", DEFAULT_RETENTION, raw);
                return DEFAULT_RETENTION;
            }
            return parsed;
        } catch (RuntimeException ex) {
            log.warn("保留期配置无法解析，按默认 {} 处理 value={}", DEFAULT_RETENTION, raw);
            return DEFAULT_RETENTION;
        }
    }
}
