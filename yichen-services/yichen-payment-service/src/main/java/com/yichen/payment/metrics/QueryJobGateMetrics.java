package com.yichen.payment.metrics;

import com.yichen.payment.job.QueryJobGate;
import io.micrometer.core.instrument.Gauge;
import io.micrometer.core.instrument.MeterRegistry;
import org.springframework.stereotype.Component;

/**
 * 主动查单门闩的指标：{@code yichen_payment_query_job_paused} 与 {@code _skipped_rounds}。
 *
 * <p>门闩是手工动作（验证脚本独占游标、排查时临时停手），风险是**暂停之后忘了恢复**——
 * 主动查单停摆不像报错那么显眼，丢的是"渠道回调没到、靠主动查能补回来"的单，
 * 订单会一直停在 PENDING_PAYMENT，等到超时关单。所以这两个数要能被 Prometheus 看见。
 *
 * <p>和积压指标的区别：这两个值本来就在内存里，Gauge 直接读 {@link QueryJobGate} 的原子变量，
 * 不需要 {@code @Scheduled} 刷新，也不查库。
 */
@Component
public class QueryJobGateMetrics {

    public QueryJobGateMetrics(QueryJobGate gate, MeterRegistry registry) {
        Gauge.builder("yichen_payment_query_job_paused", gate, g -> g.isPaused() ? 1d : 0d)
                .description("主动查单定时任务是否被暂停（1=暂停中）")
                .register(registry);
        Gauge.builder("yichen_payment_query_job_skipped_rounds", gate, QueryJobGate::skippedRounds)
                .description("累计被门闩挡掉的定时查单轮次")
                .register(registry);
        // 暂停中的秒数（没暂停是 0）：看板上直接是"已经停了 N 秒"，告警按它分级
        Gauge.builder("yichen_payment_query_job_pause_seconds", gate, QueryJobGate::pausedSeconds)
                .description("本次暂停已持续的秒数（未暂停为 0）")
                .register(registry);
        Gauge.builder("yichen_payment_query_job_last_pause_seconds", gate, QueryJobGate::lastPauseSeconds)
                .description("最近一次完整暂停的时长（秒），复盘用")
                .register(registry);
        Gauge.builder("yichen_payment_query_job_pause_count", gate, QueryJobGate::pauseCount)
                .description("累计暂停次数")
                .register(registry);
    }
}
