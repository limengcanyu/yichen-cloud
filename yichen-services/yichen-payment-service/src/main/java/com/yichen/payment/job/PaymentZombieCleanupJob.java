package com.yichen.payment.job;

import com.yichen.api.client.OrderInternalClient;
import com.yichen.api.dto.OrderStatusDTO;
import com.yichen.common.core.api.Result;
import com.yichen.payment.dto.ZombieCleanupResult;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.service.PaymentPersistService;
import java.util.List;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * 存量僵尸支付单清理：订单已经关了、支付单还挂着 WAIT_PAY。
 *
 * <p>这些单是第五十一轮之前的代码造出来的——关单只改订单表、不碰支付表，一笔一单。
 * 关单同步上线后不再新增，但库里已经积下近两千条：它们不会影响正确性（时间窗早就过了，
 * 主动查单不会再问），却会让所有"待支付单数量"的统计口径失真，也让每次排查都得先手工过滤。
 *
 * <p><b>为什么不直接写一条 UPDATE</b>：跨库、跨服务的状态判断放在 SQL 里，等于把"订单是不是
 * 真关了"交给一个没人复核的语句；改错了没有回滚、没有记录，下次再出问题还是靠猜。
 * 这里逐条去问订单服务，确认之后才关，并且每次都留一条 {@code t_payment_status_log} 流水。
 *
 * <p>三条安全线：
 *
 * <ul>
 *   <li>只处理足够老的单（{@code min-age-minutes}，默认 60），正在付款的单不碰；
 *   <li>订单服务查不到就跳过（{@code null}），"不知道"绝不等于"可以清"；
 *   <li>订单还在等付款（PENDING_PAYMENT）或已支付（PAID）一律不动——前者是正常在途单，
 *       后者说明历史数据有问题，得人工看。
 * </ul>
 */
@Component
@ConditionalOnProperty(
        prefix = "yichen.payment.zombie-cleanup",
        name = "enabled",
        havingValue = "true",
        matchIfMissing = true)
public class PaymentZombieCleanupJob {

    private static final Logger log = LoggerFactory.getLogger(PaymentZombieCleanupJob.class);

    private static final String STATUS_CANCELLED = "CANCELLED";
    private static final String REASON_ORDER_CANCELLED = "ORDER_CANCELLED";
    private static final String REASON_ORDER_MISSING = "ORDER_MISSING";

    /**
     * 连续这么多次问不到订单服务，就认为它挂了，本轮直接收工。
     * 否则一轮要白打几百次 Feign，日志刷屏，还拖慢正常请求。
     */
    private static final int UNKNOWN_ABORT_THRESHOLD = 20;

    private final PaymentPersistService persistService;
    private final OrderInternalClient orderClient;

    @Value("${yichen.payment.zombie-cleanup.min-age-minutes:60}")
    private long minAgeMinutes = 60L;

    @Value("${yichen.payment.zombie-cleanup.batch-size:100}")
    private int batchSize = 100;

    @Value("${yichen.payment.zombie-cleanup.max-batches:5}")
    private int maxBatches = 5;

    @Value("${yichen.payment.zombie-cleanup.max-duration-millis:20000}")
    private long maxDurationMillis = 20_000L;

    public PaymentZombieCleanupJob(PaymentPersistService persistService, OrderInternalClient orderClient) {
        this.persistService = persistService;
        this.orderClient = orderClient;
    }

    @Scheduled(
            initialDelayString = "${yichen.payment.zombie-cleanup.initial-delay:90s}",
            fixedDelayString = "${yichen.payment.zombie-cleanup.interval:300s}")
    public void scheduledCleanup() {
        ZombieCleanupResult result = cleanup(minAgeMinutes, maxBatches);
        if (result.closed() > 0) {
            log.info(
                    "僵尸支付单清理完成 扫描={} 关闭={} 跳过={} 失败={}",
                    result.scanned(),
                    result.closed(),
                    result.skipped(),
                    result.failed());
        }
    }

    /** 手动触发也走它，参数可覆盖，方便验证脚本造短窗口的场景 */
    public ZombieCleanupResult cleanup(long minAgeMinutesParam, int maxBatchesParam) {
        long budgetEnd = System.currentTimeMillis() + maxDurationMillis;
        long afterId = 0L;
        int scanned = 0;
        int closed = 0;
        int skipped = 0;
        int failed = 0;
        int unknownStreak = 0;
        for (int batch = 0; batch < maxBatchesParam; batch++) {
            List<PaymentEntity> candidates =
                    persistService.findZombieCandidates(minAgeMinutesParam, afterId, batchSize);
            if (candidates.isEmpty()) {
                break;
            }
            for (PaymentEntity payment : candidates) {
                // 预算必须在每一条之前检查，不能只在一批之后：一批 100 条，每条按读超时
                // 2 秒算就是 200 秒，等批末再检查等于没有预算
                if (System.currentTimeMillis() >= budgetEnd) {
                    log.warn("僵尸支付单清理超出时间预算 已扫描={} 已关闭={}", scanned, closed);
                    return new ZombieCleanupResult(scanned, closed, skipped, failed);
                }
                scanned++;
                try {
                    OrderStatusDTO status = queryOrderStatus(payment.getOrderNo());
                    if (status == null) {
                        unknownStreak++;
                        skipped++;
                        if (unknownStreak >= UNKNOWN_ABORT_THRESHOLD) {
                            log.warn("连续 {} 次查不到订单状态，本轮提前结束", unknownStreak);
                            return new ZombieCleanupResult(scanned, closed, skipped, failed);
                        }
                        continue;
                    }
                    unknownStreak = 0;
                    String reason = resolveReason(status);
                    if (reason == null) {
                        skipped++;
                        continue;
                    }
                    if (persistService.closeAsZombie(payment, reason)) {
                        closed++;
                        log.info(
                                "关闭僵尸支付单 paymentNo={} orderNo={} 订单状态={} 原因={}",
                                payment.getPaymentNo(),
                                payment.getOrderNo(),
                                status.status(),
                                reason);
                    } else {
                        // 条件更新 0 行：这一瞬间用户付款了，或者别的任务处理过
                        skipped++;
                    }
                } catch (RuntimeException ex) {
                    failed++;
                    log.warn("清理僵尸支付单失败 paymentNo={}", payment.getPaymentNo(), ex);
                }
            }
            Long lastId = candidates.get(candidates.size() - 1).getId();
            if (candidates.size() < batchSize || lastId == null) {
                break;
            }
            afterId = lastId;
        }
        return new ZombieCleanupResult(scanned, closed, skipped, failed);
    }

    /** 订单已取消或压根不存在才清；还在等付款、已支付的一律不动 */
    private String resolveReason(OrderStatusDTO status) {
        if (status.missing()) {
            return REASON_ORDER_MISSING;
        }
        if (STATUS_CANCELLED.equals(status.status())) {
            return REASON_ORDER_CANCELLED;
        }
        return null;
    }

    /** 返回 null 表示这轮不知道（订单服务不可用），调用方必须跳过 */
    private OrderStatusDTO queryOrderStatus(String orderNo) {
        try {
            Result<OrderStatusDTO> result = orderClient.statusOf(orderNo);
            return result == null ? null : result.data();
        } catch (RuntimeException ex) {
            log.warn("查询订单状态失败 orderNo={}", orderNo, ex);
            return null;
        }
    }
}
