package com.yichen.payment.service;

import com.yichen.payment.entity.RefundEntity;
import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.MeterRegistry;
import java.time.LocalDateTime;
import java.util.List;
import java.util.Optional;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;

/**
 * 退款自动查单：{@code UNKNOWN} 原来是死胡同——自动重试不捞它，{@code execute} 拒绝它，
 * 只能等人去渠道后台看一眼再手工 {@code resolve}。付款侧早就不是这样（{@code PaymentQueryRunner}），
 * 退款侧一直没有对应物，因为渠道连"这笔退款的流水号"都没回过我们。
 *
 * <p>只做**确定答案**的定性：渠道说退成了且金额对得上 → {@code REFUNDED}；渠道说退失败了 → {@code FAILED}。
 * 查不到、金额不一致、查单抛异常，一律不动。凭"查不到"判"没退"就是重复退款。
 *
 * <p>扫描按 {@code update_time} 倒序（和付款侧相反，理由见 docs/design/refund-auto-query.md）：
 * 退款没有时间窗，正序 + limit 会让最老的一批查不到的单永久占住窗口。
 */
@Service
public class RefundQueryRunner {

    private static final Logger log = LoggerFactory.getLogger(RefundQueryRunner.class);

    private final RefundPersistService persistService;
    private final RefundQueryGateway queryGateway;

    private final long minAgeMinutes;
    private final int batchSize;
    private final int maxBatches;
    private final long maxDurationMillis;

    private final Counter runs;
    private final Counter scanned;
    private final Counter refunded;
    private final Counter failed;
    private final Counter notFound;
    private final Counter amountMismatch;
    private final Counter errors;
    private final Counter skipped;

    public RefundQueryRunner(
            RefundPersistService persistService,
            RefundQueryGateway queryGateway,
            MeterRegistry registry,
            @Value("${yichen.payment.refund.query.min-age-minutes:5}") long minAgeMinutes,
            @Value("${yichen.payment.refund.query.batch-size:50}") int batchSize,
            @Value("${yichen.payment.refund.query.max-batches:4}") int maxBatches,
            @Value("${yichen.payment.refund.query.max-duration-millis:20000}") long maxDurationMillis) {
        this.persistService = persistService;
        this.queryGateway = queryGateway;
        this.minAgeMinutes = minAgeMinutes;
        this.batchSize = batchSize;
        this.maxBatches = maxBatches;
        this.maxDurationMillis = maxDurationMillis;
        this.runs = counter(registry, "runs");
        this.scanned = counter(registry, "scanned");
        this.refunded = counter(registry, "refunded");
        this.failed = counter(registry, "failed");
        this.notFound = counter(registry, "not_found");
        this.amountMismatch = counter(registry, "amount_mismatch");
        this.errors = counter(registry, "error");
        this.skipped = counter(registry, "skipped");
    }

    private static Counter counter(MeterRegistry registry, String result) {
        return Counter.builder("yichen_payment_refund_query_total")
                .tag("result", result)
                .description("退款自动查单的处置结果分布")
                .register(registry);
    }

    /** 一轮的结果。{@code truncated} 表示被时间预算掐断，剩下的留给下一轮 */
    public record Summary(int scanned, int refunded, int failed, int notFound, int truncated, int errors) {}

    /** 单笔处置结果，和指标 tag 同名 */
    private enum Outcome {
        REFUNDED,
        FAILED,
        NOT_FOUND,
        AMOUNT_MISMATCH,
        SKIPPED
    }

    public Summary runOnce() {
        runs.increment();
        long budgetEnd = System.currentTimeMillis() + maxDurationMillis;
        List<RefundEntity> unknowns = persistService.findUnknownOlderThan(minAgeMinutes, batchSize * maxBatches);
        int seen = 0;
        int settledOut = 0;
        int failedOut = 0;
        int notFoundOut = 0;
        int errorOut = 0;
        boolean truncated = false;
        for (RefundEntity refund : unknowns) {
            // 每条之前检查预算：查单最坏就是渠道问答一次往返，一批之后检查会把 20 秒拖成几分钟
            if (System.currentTimeMillis() >= budgetEnd) {
                truncated = true;
                log.warn("退款自动查单超出时间预算，剩余 {} 笔留给下一轮 已扫描={}", unknowns.size() - seen, seen);
                break;
            }
            seen++;
            scanned.increment();
            try {
                switch (queryAndApply(refund)) {
                    case REFUNDED:
                        settledOut++;
                        refunded.increment();
                        break;
                    case FAILED:
                        failedOut++;
                        failed.increment();
                        break;
                    case NOT_FOUND:
                        notFoundOut++;
                        notFound.increment();
                        break;
                    case AMOUNT_MISMATCH:
                        amountMismatch.increment();
                        break;
                    default:
                        skipped.increment();
                        break;
                }
            } catch (RuntimeException ex) {
                // 单笔查单失败不影响同批后面的单，也不能据此定性——下一轮还会捞到它
                errorOut++;
                errors.increment();
                log.warn("退款自动查单处理失败 refundNo={}", refund.getRefundNo(), ex);
            }
        }
        if (seen > 0) {
            log.info(
                    "退款自动查单完成 扫描={} 定性为已退={} 定性为失败={} 渠道查不到={} 异常={} 掐断={}",
                    seen,
                    settledOut,
                    failedOut,
                    notFoundOut,
                    errorOut,
                    truncated);
        }
        return new Summary(seen, settledOut, failedOut, notFoundOut, truncated ? 1 : 0, errorOut);
    }

    private Outcome queryAndApply(RefundEntity refund) {
        Optional<RefundTrade> found = queryGateway.queryRefund(refund.getRefundNo());
        if (found.isEmpty()) {
            // 渠道那边没有这笔：可能还没落库，也可能已清账。这不是"没退成"，不能动
            log.info("退款查单渠道查不到，保持结果未知 refundNo={} amount={}", refund.getRefundNo(), refund.getAmount());
            return Outcome.NOT_FOUND;
        }
        RefundTrade trade = found.get();
        if (trade.amount() == null || trade.amount().compareTo(refund.getAmount()) != 0) {
            // 金额对不上说明渠道那边记的不是这张单（或部分退款口径不同），宁可不动也不按错金额落定
            log.error(
                    "退款查单金额不一致，跳过 refundNo={} refundAmount={} channelAmount={}",
                    refund.getRefundNo(),
                    refund.getAmount(),
                    trade.amount());
            return Outcome.AMOUNT_MISMATCH;
        }
        if (!trade.success()) {
            // 渠道明确回了"退款失败"：钱没动，是可以确定的答案
            boolean done = persistService.resolveUnknown(
                    refund.getRefundNo(), "FAILED", null, "自动查单：渠道确认退款失败 tradeNo=" + trade.tradeNo());
            if (done) {
                log.warn("退款自动查单定性为失败 refundNo={} tradeNo={}", refund.getRefundNo(), trade.tradeNo());
                return Outcome.FAILED;
            }
            return concurrentSkip(refund);
        }
        boolean done = persistService.resolveUnknown(
                refund.getRefundNo(), "REFUNDED", LocalDateTime.now(), "自动查单：渠道确认退款成功 tradeNo=" + trade.tradeNo());
        if (done) {
            log.warn("退款自动查单定性为已退 refundNo={} tradeNo={}", refund.getRefundNo(), trade.tradeNo());
            return Outcome.REFUNDED;
        }
        return concurrentSkip(refund);
    }

    /** 条件更新没改到行：说明这条单刚被人手工收尾、或另一个线程已经定性过了 */
    private Outcome concurrentSkip(RefundEntity refund) {
        log.info("退款查单期间状态已被并发修改，跳过 refundNo={}", refund.getRefundNo());
        return Outcome.SKIPPED;
    }
}
