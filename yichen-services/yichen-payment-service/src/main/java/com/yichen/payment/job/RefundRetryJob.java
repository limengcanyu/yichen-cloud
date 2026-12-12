package com.yichen.payment.job;

import com.yichen.payment.entity.RefundEntity;
import com.yichen.payment.service.RefundPersistService;
import com.yichen.payment.service.RefundService;
import java.util.List;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * 退款重试。渠道抖动、接口超时会留下未完成的退款单，每 60 秒捞一批重试。
 * 失败次数在 {@code RefundService#execute} 里累加，到上限置 FAILED 转人工，这里不再捞。
 */
@Component
@ConditionalOnProperty(prefix = "yichen.refund.retry", name = "enabled", havingValue = "true", matchIfMissing = true)
public class RefundRetryJob {

    private static final Logger log = LoggerFactory.getLogger(RefundRetryJob.class);
    private static final int BATCH_SIZE = 50;
    private static final int MAX_ATTEMPTS = 3;

    private final RefundPersistService persistService;
    private final RefundService refundService;

    /** 一轮最多跑这么久。渠道再慢也不能把这条调度线程按在上一轮里出不来 */
    @Value("${yichen.refund.retry.max-duration-millis:20000}")
    private long maxDurationMillis = 20_000L;

    public RefundRetryJob(RefundPersistService persistService, RefundService refundService) {
        this.persistService = persistService;
        this.refundService = refundService;
    }

    @Scheduled(
            initialDelayString = "${yichen.refund.retry.initial-delay:50s}",
            fixedDelayString = "${yichen.refund.retry.interval:60s}")
    public void retryPendingRefunds() {
        List<RefundEntity> pending = persistService.findRetryable(MAX_ATTEMPTS, BATCH_SIZE);
        if (pending.isEmpty()) {
            return;
        }
        long budgetEnd = System.currentTimeMillis() + maxDurationMillis;
        int done = 0;
        int skipped = 0;
        for (RefundEntity refund : pending) {
            // 每一条之前检查：单笔渠道调用最坏就是 channel-timeout-millis，
            // 只在批末检查的话一批 50 笔能把 20 秒预算拖成好几分钟
            if (System.currentTimeMillis() >= budgetEnd) {
                skipped = pending.size() - done - skipped;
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
    }
}
