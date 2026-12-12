package com.yichen.payment.job;

import com.yichen.payment.service.RefundRetryRunner;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * 退款重试的定时入口。渠道抖动、接口超时会留下未完成的退款单，每 60 秒捞一批重试。
 *
 * <p>真正的逻辑在 {@link RefundRetryRunner}：这里只剩调度。手工触发（运维排障、验证脚本）
 * 走的是同一个 runner，不能有两份实现。
 */
@Component
@ConditionalOnProperty(prefix = "yichen.refund.retry", name = "enabled", havingValue = "true", matchIfMissing = true)
public class RefundRetryJob {

    private final RefundRetryRunner runner;

    public RefundRetryJob(RefundRetryRunner runner) {
        this.runner = runner;
    }

    @Scheduled(
            initialDelayString = "${yichen.refund.retry.initial-delay:50s}",
            fixedDelayString = "${yichen.refund.retry.interval:60s}")
    public void retryPendingRefunds() {
        runner.runOnce();
    }
}
