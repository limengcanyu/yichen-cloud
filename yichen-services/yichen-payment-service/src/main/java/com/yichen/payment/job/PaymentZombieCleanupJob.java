package com.yichen.payment.job;

import com.yichen.api.client.OrderInternalClient;
import com.yichen.api.dto.OrderStatusDTO;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.api.Result;
import com.yichen.payment.dto.ZombieCleanupResult;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.service.PaymentPersistService;
import java.time.Duration;
import java.time.LocalDateTime;
import java.util.List;
import java.util.Optional;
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
 *
 * <p><b>为什么每轮不能从 id=0 开始</b>：一轮最多 {@code max-batches × batch-size} 条（默认 500）。
 * 队头要是堆了 500 条"清不动"的单——订单还在等付款、或者已付却挂着 WAIT_PAY 的历史脏单——
 * 每轮捞到的都是这同一批，排在后面的真僵尸永远轮不到。而"清不动"里最典型的那种
 * （订单还 PENDING_PAYMENT）15 分钟后就会超时关单、变成可清理的，所以也不能干脆把他们跳过。
 *
 * <p>做法和主动查单（{@code PaymentQueryRunner}）一样，用 Redis 记一个游标：
 *
 * <ul>
 *   <li>每批处理完推到最后一条的 id，<b>不论这批里是关掉了还是跳过了</b>——跳过是"这轮判断不动"，
 *       不是失败，卡在它身上就是上一条说的堵塞；
 *   <li>扫到底（不满一批）就清空游标，下一轮从头再来。清空是有必要的：那些当时还在等付款的单，
 *       这会儿可能已经超时关单了，得回头再看一眼；
 *   <li>Redis 读不到游标就当成 0，等于降级回"每轮从头扫"，不会更坏。
 * </ul>
 *
 * <p>清空后从头重扫，已关闭的单不再满足 {@code status = WAIT_PAY}，不会重复问。真正会反复被问的
 * 只剩"永久清不动"的（订单 PAID 的脏单）——这种每轮打完如果一条都没关，会打一条 warn，
 * 让人知道该人工处理了。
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

    /** 扫到哪儿了。和主动查单用同一套理由：不记下来，渠道慢/单子多时会反复扫同一批 */
    static final String CURSOR_KEY = "yichen:payment:zombie:cursor";

    /** 游标只是"上次扫到哪"，放一天足够；过期等于从头开始，不会漏单 */
    private static final Duration CURSOR_TTL = Duration.ofDays(1);

    /** 没有游标时从"时间的最小值"开始扫，语义上等于"从最老的一条起" */
    private static final LocalDateTime CURSOR_EPOCH = LocalDateTime.of(1970, 1, 1, 0, 0);

    private final PaymentPersistService persistService;
    private final OrderInternalClient orderClient;
    private final RedisCacheHelper cacheHelper;

    @Value("${yichen.payment.zombie-cleanup.min-age-minutes:60}")
    private long minAgeMinutes = 60L;

    @Value("${yichen.payment.zombie-cleanup.batch-size:100}")
    private int batchSize = 100;

    @Value("${yichen.payment.zombie-cleanup.max-batches:5}")
    private int maxBatches = 5;

    @Value("${yichen.payment.zombie-cleanup.max-duration-millis:20000}")
    private long maxDurationMillis = 20_000L;

    public PaymentZombieCleanupJob(
            PaymentPersistService persistService, OrderInternalClient orderClient, RedisCacheHelper cacheHelper) {
        this.persistService = persistService;
        this.orderClient = orderClient;
        this.cacheHelper = cacheHelper;
    }

    @Scheduled(
            initialDelayString = "${yichen.payment.zombie-cleanup.initial-delay:90s}",
            fixedDelayString = "${yichen.payment.zombie-cleanup.interval:300s}")
    public void scheduledCleanup() {
        ZombieCleanupResult result = cleanup(minAgeMinutes, maxBatches, batchSize);
        if (result.closed() > 0) {
            log.info(
                    "僵尸支付单清理完成 扫描={} 关闭={} 跳过={} 失败={}",
                    result.scanned(),
                    result.closed(),
                    result.skipped(),
                    result.failed());
        } else if (result.scanned() > 0) {
            // 扫了一批但一条都没关：队头多半是被"订单还在等付款"或在途脏单堵住了。
            // 游标会继续往前推，但这些单每清空一圈就会再被问一次，得让人知道。
            log.warn(
                    "僵尸支付单清理：本轮扫描 {} 条一条都没关（跳过 {}，失败 {}），队头可能被清不动的单堵住",
                    result.scanned(),
                    result.skipped(),
                    result.failed());
        }
    }

    /** 手动触发也走它，参数可覆盖，方便验证脚本造短窗口的场景 */
    public ZombieCleanupResult cleanup(long minAgeMinutesParam, int maxBatchesParam) {
        return cleanup(minAgeMinutesParam, maxBatchesParam, batchSize);
    }

    /** 批量大小也可以覆盖：验证脚本要把一轮的容量压到十几条，才能用小数据复现队头堵塞 */
    public ZombieCleanupResult cleanup(long minAgeMinutesParam, int maxBatchesParam, int batchSizeParam) {
        long budgetEnd = System.currentTimeMillis() + maxDurationMillis;
        Cursor cursor = loadCursor();
        LocalDateTime afterCreateTime = cursor == null ? CURSOR_EPOCH : cursor.createTime();
        long afterId = cursor == null ? 0L : cursor.id();
        int scanned = 0;
        int closed = 0;
        int skipped = 0;
        int failed = 0;
        int unknownStreak = 0;
        for (int batch = 0; batch < maxBatchesParam; batch++) {
            List<PaymentEntity> candidates =
                    persistService.findZombieCandidates(minAgeMinutesParam, afterCreateTime, afterId, batchSizeParam);
            if (candidates.isEmpty()) {
                clearCursor();
                break;
            }
            for (PaymentEntity payment : candidates) {
                // 预算必须在每一条之前检查，不能只在一批之后：一批 100 条，每条按读超时
                // 2 秒算就是 200 秒，等批末再检查等于没有预算
                if (System.currentTimeMillis() >= budgetEnd) {
                    // 游标停在上一个处理完的批次末尾：这一条还没问过，下一轮从它开始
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
            PaymentEntity last = candidates.get(candidates.size() - 1);
            if (last.getCreateTime() == null || last.getId() == null) {
                // 理论上不该发生（两列都非空），真遇上了就别拿它当游标，否则下一轮原地踏步
                clearCursor();
                break;
            }
            // 不论这批是关掉了还是跳过了都推进：skip 不是失败，卡在它身上就是队头堵塞
            afterCreateTime = last.getCreateTime();
            afterId = last.getId();
            saveCursor(afterCreateTime, afterId);
            if (candidates.size() < batchSizeParam) {
                // 不满一批说明扫到底了。清空游标，下一轮从头再来——
                // 那些当时还在等付款的单，这会儿可能已经超时关单了
                clearCursor();
                break;
            }
        }
        return new ZombieCleanupResult(scanned, closed, skipped, failed);
    }

    /** 排序键是 (create_time, id)，游标也得是两列，否则 create_time 相同时会重复或漏 */
    record Cursor(LocalDateTime createTime, long id) {}

    /** null / 格式不对 / Redis 不可用，一律当成没有游标（从头开始），不能因为游标坏了就整个任务不跑 */
    private Cursor loadCursor() {
        Optional<String> raw = cacheHelper.get(CURSOR_KEY, String.class);
        if (raw.isEmpty()) {
            return null;
        }
        String value = raw.get();
        int bar = value.indexOf('|');
        if (bar <= 0) {
            log.warn("僵尸清理游标格式不对，从头开始 raw={}", value);
            return null;
        }
        try {
            return new Cursor(LocalDateTime.parse(value.substring(0, bar)), Long.parseLong(value.substring(bar + 1)));
        } catch (RuntimeException ex) {
            log.warn("僵尸清理游标解析失败，从头开始 raw={}", value, ex);
            return null;
        }
    }

    private void saveCursor(LocalDateTime createTime, long id) {
        cacheHelper.set(CURSOR_KEY, createTime + "|" + id, CURSOR_TTL);
    }

    private void clearCursor() {
        cacheHelper.delete(CURSOR_KEY);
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
