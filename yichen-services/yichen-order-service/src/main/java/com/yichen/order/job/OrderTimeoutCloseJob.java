package com.yichen.order.job;

import com.yichen.api.client.PaymentClient;
import com.yichen.api.dto.PaymentCloseResult;
import com.yichen.common.core.api.Result;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.service.OrderPersistService;
import com.yichen.order.service.OrderStockReleaseService;
import java.time.LocalDateTime;
import java.util.List;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.core.env.Environment;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * 订单超时关单 + 库存回补。
 *
 * <p>待支付订单超过 {@code yichen.order.timeout-minutes} 分钟未支付，自动关单并回补库存。
 * 关单前必查一次支付服务：用户可能已经付了钱、只是事件还没到，这种单要推进成 PAID 而不是关掉。
 * 只有确实拿不到支付状态、且订单本身有支付单号时才跳过本轮——宁可晚关，也不能把已付款的单关掉。
 *
 * <p>回补库存复用库存服务的 {@code /internal/inventory/rollback}，它按 (订单号, 商品, 类型) 唯一索引幂等，
 * 重复调用不会多加库存。回补失败记到 {@code release_attempts}，下一轮重试，超过阈值留给人工。
 */
@Component
@ConditionalOnProperty(
        prefix = "yichen.order.timeout-close",
        name = "enabled",
        havingValue = "true",
        matchIfMissing = true)
public class OrderTimeoutCloseJob {

    private static final Logger log = LoggerFactory.getLogger(OrderTimeoutCloseJob.class);
    private static final int BATCH_SIZE = 50;
    /** 一轮最多扫多少批。50 × 10 = 500 单/轮，积压时比"每轮固定 50 单"快一个数量级 */
    private static final int MAX_BATCHES_PER_RUN = 10;
    /** 一轮最多跑多久。到点就停，剩下的留给下一轮，别让一个任务占着调度线程 */
    private static final long MAX_DURATION_MILLIS = 20_000L;

    private static final int MAX_RELEASE_ATTEMPTS = 5;
    private static final String STATUS_WAIT_PAY = "WAIT_PAY";
    private static final String TIMEOUT_MINUTES_KEY = "yichen.order.timeout-minutes";
    private static final long DEFAULT_TIMEOUT_MINUTES = 15;

    private final OrderPersistService persistService;
    private final PaymentClient paymentClient;
    private final OrderStockReleaseService stockReleaseService;
    private final Environment environment;

    public OrderTimeoutCloseJob(
            OrderPersistService persistService,
            PaymentClient paymentClient,
            OrderStockReleaseService stockReleaseService,
            Environment environment) {
        this.persistService = persistService;
        this.paymentClient = paymentClient;
        this.stockReleaseService = stockReleaseService;
        this.environment = environment;
    }

    @Scheduled(
            initialDelayString = "${yichen.order.timeout-close.initial-delay:45s}",
            fixedDelayString = "${yichen.order.timeout-close.interval:60s}")
    public void closeTimeoutOrders() {
        long timeoutMinutes = resolveTimeoutMinutes();
        LocalDateTime deadline = LocalDateTime.now().minusMinutes(timeoutMinutes);
        long budgetEnd = System.currentTimeMillis() + MAX_DURATION_MILLIS;
        long cursor = 0L;
        int scanned = 0;
        int closed = 0;
        int paidLate = 0;
        // 单批 50 单，积压 200 单要跑 4 轮才清得完，而每轮间隔 60 秒——
        // 高峰时段订单积压得比关得快，库存迟迟不释放。这里改成一轮多批，按 id 游标翻页。
        for (int batch = 0; batch < MAX_BATCHES_PER_RUN; batch++) {
            List<OrderEntity> candidates = persistService.findTimeoutUnpaid(deadline, cursor, BATCH_SIZE);
            if (candidates.isEmpty()) {
                break;
            }
            scanned += candidates.size();
            for (OrderEntity order : candidates) {
                try {
                    PaymentCloseResult close = closePayment(order.getOrderNo());
                    if (close == null && hasPaymentNo(order)) {
                        log.warn("无法确认支付状态，本轮跳过该订单 orderNo={}", order.getOrderNo());
                        continue;
                    }
                    if (close != null && close.paid()) {
                        // 付了钱只是事件没送到（或查渠道查到已收款）：推进成 PAID，不关单
                        if (persistService.markPaid(order.getOrderNo(), close.paymentNo())) {
                            paidLate++;
                            log.warn("关单前发现已支付，订单已补齐为 PAID orderNo={}", order.getOrderNo());
                        }
                        continue;
                    }
                    if (close != null && !close.closed() && STATUS_WAIT_PAY.equals(close.status())) {
                        // 关闭没成功（并发改动）：支付单还开着就不能关订单，下一轮重来
                        log.warn("支付单未关闭成功，本轮跳过该订单 orderNo={}", order.getOrderNo());
                        continue;
                    }
                    if (persistService.markCancelled(order.getOrderNo())) {
                        closed++;
                        log.info("订单超时关闭 orderNo={} 超时阈值={}分钟", order.getOrderNo(), timeoutMinutes);
                        stockReleaseService.release(order.getOrderNo());
                    }
                } catch (RuntimeException ex) {
                    // 单笔失败不影响整批，下一轮还会捞到
                    log.warn("超时关单处理失败 orderNo={}", order.getOrderNo(), ex);
                }
            }
            Long lastId = candidates.get(candidates.size() - 1).getId();
            if (candidates.size() < BATCH_SIZE || lastId == null || lastId <= 0L) {
                break;
            }
            cursor = lastId;
            if (System.currentTimeMillis() >= budgetEnd) {
                log.warn("超时关单超出单次时间预算，剩余积压留给下一轮 已扫描={} 已关闭={}", scanned, closed);
                break;
            }
        }
        if (closed > 0 || paidLate > 0) {
            log.info("超时关单完成 扫描={} 关闭={} 补付={}", scanned, closed, paidLate);
        }
    }

    /** 一轮库存回补的结果。{@code stuck} 是"重试到顶、任务不再碰"的单数，> 0 就该有人来看 */
    public record StockReleaseRetryResult(int scanned, int released, int failed, int stuck) {}

    /** 已关单但库存没补上的，重试回补。单独一轮任务，避免回补失败拖慢关单 */
    @Scheduled(
            initialDelayString = "${yichen.order.timeout-close.initial-delay:45s}",
            fixedDelayString = "${yichen.order.timeout-close.interval:60s}")
    public void retryStockRelease() {
        StockReleaseRetryResult result = retryStockRelease(MAX_RELEASE_ATTEMPTS, BATCH_SIZE);
        if (result.scanned() > 0) {
            log.info("库存回补重试完成 扫描={} 成功={} 失败={}", result.scanned(), result.released(), result.failed());
        }
        if (result.stuck() > 0) {
            // 原来这里什么都不说：attempts 到顶的单被静默丢下，库存永远少着，也没人知道有几单。
            log.warn(
                    "库存回补有 {} 单重试到顶（attempts >= {}），任务不再处理，需要人工介入；"
                            + "清单：GET /internal/orders/stock-release/stuck?maxAttempts={}",
                    result.stuck(),
                    MAX_RELEASE_ATTEMPTS,
                    MAX_RELEASE_ATTEMPTS);
        }
    }

    /**
     * 跑一轮回补，顺手把"重试到顶"的单数报出来。
     *
     * <p>抽成独立方法是为了能被内部接口手动触发（验证脚本要用小批量复现），
     * 定时任务只是薄薄一层：调它、打日志。
     */
    public StockReleaseRetryResult retryStockRelease(int maxAttempts, int limit) {
        List<OrderEntity> pending = persistService.findStockReleasePending(maxAttempts, limit);
        int released = 0;
        int failed = 0;
        for (OrderEntity order : pending) {
            try {
                if (stockReleaseService.release(order.getOrderNo())) {
                    released++;
                } else {
                    failed++;
                }
            } catch (RuntimeException ex) {
                failed++;
                log.warn("库存回补重试失败 orderNo={}", order.getOrderNo(), ex);
            }
        }
        int stuck = persistService.findStockReleaseStuck(maxAttempts, limit).size();
        return new StockReleaseRetryResult(pending.size(), released, failed, stuck);
    }

    /**
     * 每轮现读，不缓存在字段里。
     *
     * <p>Nacos 改配置时 Spring Cloud 会把新值写进 Environment（日志里的 {@code Refresh keys changed}），
     * 但不会重建已经初始化好的 bean——构造器注入的 final 字段永远是启动那一刻的值。
     * 定时任务天然每轮都该用最新阈值，直接读 Environment 比挂 {@code @RefreshScope} 简单，
     * 也不会有"刷新时 bean 正好在执行"导致的半新半旧。
     *
     * <p>注意 {@code @Scheduled} 的 initial-delay / interval 仍然是启动时解析的，
     * 改这两项要重启——框架层的限制，不是这里能解决的。
     */
    private long resolveTimeoutMinutes() {
        Long configured = environment.getProperty(TIMEOUT_MINUTES_KEY, Long.class);
        if (configured == null) {
            return DEFAULT_TIMEOUT_MINUTES;
        }
        if (configured <= 0) {
            // 0 或负数会让所有待支付订单在下一轮被立刻关掉，等于把支付入口关了，按配错处理
            log.warn("超时关单阈值配置异常，回退到默认值 {} 分钟 actual={}", DEFAULT_TIMEOUT_MINUTES, configured);
            return DEFAULT_TIMEOUT_MINUTES;
        }
        return configured;
    }

    /** 有支付单号的订单，才可能已经付过钱 */
    private boolean hasPaymentNo(OrderEntity order) {
        return order.getPaymentNo() != null && !order.getPaymentNo().isBlank();
    }

    /**
     * 关单前关闭支付单。返回 {@code null} 表示问不到（下游不可用或压根没有支付单），
     * 需要调用方结合订单上有没有支付单号来决定跳过还是继续。
     *
     * <p>为什么不先查状态再关：两次调用之间有一段空窗，用户正好在那一刻付款，回调进来时
     * 订单已经被关掉，只能退款。现在一次调用内部先问渠道再改库，空窗被压在服务端一个方法里，
     * 而且渠道说已收款就直接改补付，根本不会走到关单。
     */
    private PaymentCloseResult closePayment(String orderNo) {
        try {
            Result<PaymentCloseResult> result = paymentClient.closeByOrderNo(orderNo);
            return result == null ? null : result.data();
        } catch (RuntimeException ex) {
            log.warn("关闭支付单失败 orderNo={}", orderNo, ex);
            return null;
        }
    }
}
