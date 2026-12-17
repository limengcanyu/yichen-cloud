package com.yichen.payment.job;

import com.yichen.payment.service.RefundQueryRunner;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * 退款自动查单的定时壳，逻辑全在 {@link RefundQueryRunner}。
 *
 * <p>拆开的理由和 {@code PaymentQueryJob} 一样：关掉定时任务之后，排障还得有一条手工路径
 * （{@code POST /internal/refunds/query/run}），验证脚本也需要"立刻跑一轮"而不是等两分钟。
 *
 * <p>没有加 {@code QueryJobGate}：那个闸门是给付款查单的暂停/恢复用的，两件事共用一个闸门会互相
 * 卡住。这里也不需要——{@code fixedDelay} 本身不会自我重叠，手工触发撞上定时任务的并发由
 * {@code AND status='UNKNOWN'} 的条件更新兜住。
 */
@Component
@ConditionalOnProperty(
        prefix = "yichen.payment.refund.query",
        name = "enabled",
        havingValue = "true",
        matchIfMissing = true)
public class RefundQueryJob {

    private static final Logger log = LoggerFactory.getLogger(RefundQueryJob.class);

    private final RefundQueryRunner runner;

    public RefundQueryJob(RefundQueryRunner runner) {
        this.runner = runner;
    }

    @Scheduled(
            initialDelayString = "${yichen.payment.refund.query.initial-delay:90s}",
            fixedDelayString = "${yichen.payment.refund.query.interval:120s}")
    public void queryUnknownRefunds() {
        try {
            runner.runOnce();
        } catch (RuntimeException ex) {
            // 定时任务抛出去会被 SchedulingConfigurer 吞进日志，但这里明确记一笔，方便排查"为什么没查"
            log.error("退款自动查单本轮失败，下一轮再试", ex);
        }
    }
}
