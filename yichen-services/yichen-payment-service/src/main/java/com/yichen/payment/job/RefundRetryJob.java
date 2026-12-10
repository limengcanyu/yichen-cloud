package com.yichen.payment.job;

import com.yichen.payment.entity.RefundEntity;
import com.yichen.payment.service.RefundPersistService;
import com.yichen.payment.service.RefundService;
import java.util.List;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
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
        int done = 0;
        for (RefundEntity refund : pending) {
            try {
                refundService.execute(refund.getRefundNo());
                done++;
            } catch (RuntimeException ex) {
                // 单笔失败不影响整批，下一轮还会捞到（除非已达上限转人工）
                log.warn("退款重试未成功 refundNo={}", refund.getRefundNo(), ex);
            }
        }
        log.info("退款重试完成 扫描={} 成功={}", pending.size(), done);
    }
}
