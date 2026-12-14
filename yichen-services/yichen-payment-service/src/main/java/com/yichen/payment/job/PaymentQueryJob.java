package com.yichen.payment.job;

import com.yichen.payment.service.PaymentQueryRunner;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * 主动查单的定时调度壳，逻辑全在 {@link PaymentQueryRunner}。
 *
 * <p>拆开的理由：这个类带 {@code @ConditionalOnProperty}，关掉定时任务之后手工跑一轮还得有
 * 一条路径（{@code POST /internal/payments/query/run}），两处各写一遍逻辑早晚会跑偏。
 */
@Component
@ConditionalOnProperty(prefix = "yichen.payment.query", name = "enabled", havingValue = "true", matchIfMissing = true)
public class PaymentQueryJob {

    private static final Logger log = LoggerFactory.getLogger(PaymentQueryJob.class);

    private final PaymentQueryRunner runner;

    private final QueryJobGate gate;

    public PaymentQueryJob(PaymentQueryRunner runner, QueryJobGate gate) {
        this.runner = runner;
        this.gate = gate;
    }

    @Scheduled(
            initialDelayString = "${yichen.payment.query.initial-delay:45s}",
            fixedDelayString = "${yichen.payment.query.interval:60s}")
    public void queryWaitingPayments() {
        if (!gate.tryEnter()) {
            // 被暂停、或上一轮还没收尾：跳过这一轮，游标原地不动
            log.info("定时主动查单本轮跳过（暂停或上一轮未收尾）累计跳过={}", gate.skippedRounds());
            return;
        }
        try {
            PaymentQueryRunner.Summary summary = runner.runOnce();
            if (summary.truncated()) {
                log.warn("主动查单被时间预算掐断 扫描={} 补单={}", summary.scanned(), summary.paid());
            }
        } catch (RuntimeException ex) {
            log.error("主动查单整轮失败", ex);
        } finally {
            gate.leave();
        }
    }
}
