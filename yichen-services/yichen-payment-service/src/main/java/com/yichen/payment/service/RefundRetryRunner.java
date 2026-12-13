package com.yichen.payment.service;

import com.yichen.payment.entity.RefundEntity;
import java.util.List;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;

/**
 * 退款重试的执行体。
 *
 * <p>单独抽出来，是因为定时任务 {@code RefundRetryJob} 带 {@code @ConditionalOnProperty}——
 * 关掉定时任务后，运维还想手工跑一轮排障。两处各写一遍逻辑早晚会跑偏，所以只有一条路径。
 */
@Service
public class RefundRetryRunner {

    private static final Logger log = LoggerFactory.getLogger(RefundRetryRunner.class);

    /** 一轮最多捞多少笔 */
    static final int BATCH_SIZE = 50;

    /** 累计失败到这个次数就置 FAILED 转人工，不再自动重试 */
    static final int MAX_ATTEMPTS = 3;

    private final RefundPersistService persistService;
    private final RefundService refundService;

    /** 一轮最多跑这么久。渠道再慢也不能把这条调度线程按在上一轮里出不来 */
    private final long maxDurationMillis;

    /** 刚动过的单先不碰，给别的单让出位置 */
    private final int minGapSeconds;

    public RefundRetryRunner(
            RefundPersistService persistService,
            RefundService refundService,
            @Value("${yichen.refund.retry.max-duration-millis:20000}") long maxDurationMillis,
            @Value("${yichen.refund.retry.min-gap-seconds:30}") int minGapSeconds) {
        this.persistService = persistService;
        this.refundService = refundService;
        this.maxDurationMillis = maxDurationMillis;
        this.minGapSeconds = minGapSeconds;
    }

    /**
     * 一轮重试的结果，手工触发时直接回给调用方。
     *
     * <p>{@code stuck} 是悬单总数（UNKNOWN + FAILED）：这两个状态不在 {@code findRetryable} 的候选里，
     * 自己不会消失，只能人看。放在返回值里，是因为"本轮没事可做"时更应该把它报出来。
     */
    public record Summary(int scanned, int done, int skipped, long stuck) {}

    public Summary runOnce() {
        List<RefundEntity> pending = persistService.findRetryable(MAX_ATTEMPTS, BATCH_SIZE, minGapSeconds);
        if (pending.isEmpty()) {
            return new Summary(0, 0, 0, reportStuck());
        }
        long budgetEnd = System.currentTimeMillis() + maxDurationMillis;
        int done = 0;
        int skipped = 0;
        for (RefundEntity refund : pending) {
            // 每一条之前检查：单笔渠道调用最坏就是 channel-timeout-millis，
            // 只在批末检查的话一批 50 笔能把 20 秒预算拖成好几分钟
            if (System.currentTimeMillis() >= budgetEnd) {
                skipped = pending.size() - done;
                log.warn("退款重试超出时间预算，剩余 {} 笔留到下一轮", skipped);
                break;
            }
            try {
                refundService.execute(refund.getRefundNo());
                done++;
            } catch (RuntimeException ex) {
                // 单笔失败不影响整批，下一轮还会捞到（除非已达上限转人工）
                log.warn("退款重试未成功 refundNo={}", refund.getRefundNo(), ex);
            }
        }
        log.info("退款重试完成 扫描={} 成功={} 留到下一轮={}", pending.size(), done, skipped);
        return new Summary(pending.size(), done, skipped, reportStuck());
    }

    /** 悬单数每轮打一条 warn：UNKNOWN 是钱不知道去哪了，FAILED 是自动重试已经放弃 */
    private long reportStuck() {
        long stuck = persistService.countUnsettled();
        if (stuck > 0) {
            log.warn(
                    "有 {} 笔退款没定论（UNKNOWN 渠道超时 / FAILED 重试到上限），自动重试不会碰它们，需要人工收尾；" + "清单：GET /internal/refunds/unsettled",
                    stuck);
        }
        return stuck;
    }
}
