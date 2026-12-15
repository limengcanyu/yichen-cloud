package com.yichen.inventory.job;

import com.yichen.api.client.OrderInternalClient;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.inventory.dto.ReconcileResult;
import com.yichen.inventory.entity.InventoryLogEntity;
import com.yichen.inventory.service.InventoryService;
import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.MeterRegistry;
import java.time.Duration;
import java.time.LocalDateTime;
import java.util.List;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * 库存对账：找出"有 DEDUCT 流水、订单却不存在"的孤儿记录并回补。
 *
 * <p>这些孤儿来自跨服务调用超时：order 侧 5 秒放弃并回滚，inventory 侧的扣减在锁释放后
 * 仍然提交。第四十八轮已经把行锁等待压到 3 秒，把窗口收窄到"扣减已提交那一刻恰好超时"，
 * 但收窄不等于消除——所以还需要这个兜底任务。
 *
 * <p><b>为什么要扫描水位</b>：一轮做完只推进固定条数，而流水表只增不减。如果每轮都从 id
 * 最小处开始扫，扫到的永远是同一批历史流水，新产生的孤儿排在尾部永远轮不到（第四十九轮
 * 实跑撞上的就是这个：2256 条流水、2 条孤儿在第 1255 和第 2251 位，一轮 500 条扫一万年）。
 * 所以水位持久化在 Redis，下一轮从上轮结束处继续。
 *
 * <p>四条安全线：
 *
 * <ol>
 *   <li><b>只处理 5 分钟前的流水。</b>刚扣完还没落订单的流水是正常中间态，动它就是超卖。
 *   <li><b>必须由订单服务确认"不存在"。</b>查询失败（返回 null）时跳过，不能把"不知道"
 *       当成"不存在"——那会把真实订单的库存加回去。
 *   <li><b>查询失败时不推进水位。</b>否则这条流水被永久跳过，库存永久少这么多。但超过
 *       6 小时仍查不到（订单服务长期不可用）就放弃并推进，避免水位被一条坏数据卡死。
 *   <li><b>回补幂等。</b>靠 (order_no, product_id, 'RECONCILE') 唯一索引，重复跑不会多加。
 * </ol>
 */
@Component
@ConditionalOnProperty(
        prefix = "yichen.inventory.reconcile",
        name = "enabled",
        havingValue = "true",
        matchIfMissing = true)
public class InventoryReconcileJob {

    private static final Logger log = LoggerFactory.getLogger(InventoryReconcileJob.class);
    private static final String CURSOR_KEY = "yichen:inventory:reconcile:cursor";
    private static final Duration CURSOR_TTL = Duration.ofDays(7);
    private static final int BATCH_SIZE = 50;
    private static final int MAX_BATCHES_PER_RUN = 400;
    private static final long MAX_DURATION_MILLIS = 20_000L;
    /** 只认 5 分钟前的流水，给正常链路留足落库时间 */
    private static final int MIN_AGE_MINUTES = 5;
    /** 超过这个小时数还查不到订单，就放弃该流水并推进水位，避免永久卡死 */
    private static final int ABANDON_HOURS = 6;

    private final InventoryService inventoryService;
    private final OrderInternalClient orderClient;
    private final RedisCacheHelper cacheHelper;

    /**
     * 每轮都自增，和"回补了几条"无关。
     *
     * <p>第七十九轮才加这个：原来只有"补到了东西"才打日志，于是"任务在跑但没孤儿"和
     * "任务根本没跑"在日志上完全一样——inventory 少写了一个 {@code @EnableScheduling}，
     * 对账五十六分钟一次没执行，日志里安安静静，没有任何东西能发现。计数器就是给这种情况用的。
     */
    private final Counter runs;

    private final Counter scanned;

    private final Counter reconciled;

    public InventoryReconcileJob(
            InventoryService inventoryService,
            OrderInternalClient orderClient,
            RedisCacheHelper cacheHelper,
            MeterRegistry registry) {
        this.inventoryService = inventoryService;
        this.orderClient = orderClient;
        this.cacheHelper = cacheHelper;
        this.runs = Counter.builder("yichen_inventory_reconcile_runs_total")
                .description("库存对账执行轮数（含无事可做的空轮）")
                .register(registry);
        this.scanned = Counter.builder("yichen_inventory_reconcile_scanned_total")
                .description("库存对账累计扫描的流水条数")
                .register(registry);
        this.reconciled = Counter.builder("yichen_inventory_reconcile_reconciled_total")
                .description("库存对账累计回补的库存件数")
                .register(registry);
    }

    @Scheduled(
            initialDelayString = "${yichen.inventory.reconcile.initial-delay:600s}",
            fixedDelayString = "${yichen.inventory.reconcile.interval:600s}")
    public ReconcileResult reconcile() {
        long budgetEnd = System.currentTimeMillis() + MAX_DURATION_MILLIS;
        LocalDateTime abandonBefore = LocalDateTime.now().minusHours(ABANDON_HOURS);
        long cursor = loadCursor();
        long startCursor = cursor;
        int scanned = 0;
        int reconciled = 0;
        int skipped = 0;
        int abandoned = 0;
        for (int batch = 0; batch < MAX_BATCHES_PER_RUN; batch++) {
            List<InventoryLogEntity> candidates =
                    inventoryService.findOrphanDeductCandidates(MIN_AGE_MINUTES, cursor, BATCH_SIZE);
            if (candidates.isEmpty()) {
                break;
            }
            scanned += candidates.size();
            // 水位只能推进到"连续成功"的最后一个 id：中间一旦出现"订单服务查不到"，
            // 后面的流水即便处理成功也不能越过去，否则那条失败的下轮再也没有机会
            long advancedTo = cursor;
            boolean blocked = false;
            for (InventoryLogEntity flow : candidates) {
                boolean handled;
                try {
                    Boolean exists = queryOrderExists(flow.getOrderNo());
                    if (exists == null) {
                        boolean stale = flow.getCreateTime() != null
                                && flow.getCreateTime().isBefore(abandonBefore);
                        if (stale) {
                            abandoned++;
                            log.warn(
                                    "订单服务持续不可用，放弃该流水 orderNo={} createTime={}",
                                    flow.getOrderNo(),
                                    flow.getCreateTime());
                            handled = true;
                        } else {
                            skipped++;
                            handled = false;
                        }
                    } else if (exists) {
                        handled = true;
                    } else {
                        boolean done = inventoryService.reconcileOrphan(
                                flow.getOrderNo(), flow.getProductId(), flow.getQuantity());
                        if (done) {
                            reconciled++;
                        }
                        handled = true;
                    }
                } catch (RuntimeException ex) {
                    handled = false;
                    skipped++;
                    log.warn("对账处理失败 orderNo={}", flow.getOrderNo(), ex);
                }
                if (handled) {
                    if (!blocked) {
                        advancedTo = flow.getId();
                    }
                } else {
                    blocked = true;
                }
            }
            if (advancedTo == cursor) {
                // 整批一条都没推进（订单服务整体不可用），本轮到此为止，下轮重试
                log.warn("库存对账整批未能推进 cursor={}，本轮结束", cursor);
                break;
            }
            cursor = advancedTo;
            saveCursor(cursor);
            if (candidates.size() < BATCH_SIZE) {
                break;
            }
            if (System.currentTimeMillis() >= budgetEnd) {
                log.warn("库存对账超出单次时间预算，剩余留给下一轮 已扫描={} 已回补={}", scanned, reconciled);
                break;
            }
        }
        runs.increment();
        this.scanned.increment(scanned);
        this.reconciled.increment(reconciled);
        // 每轮一条，不看有没有补到东西：否则"跑了没事做"和"根本没跑"在日志里长得一样
        log.info(
                "库存对账完成 水位 {}->{} 扫描={} 回补={} 跳过={} 放弃={}",
                startCursor,
                cursor,
                scanned,
                reconciled,
                skipped,
                abandoned);
        return new ReconcileResult(scanned, reconciled, skipped);
    }

    private long loadCursor() {
        return cacheHelper.get(CURSOR_KEY, Long.class).orElse(0L);
    }

    private void saveCursor(long cursor) {
        cacheHelper.set(CURSOR_KEY, cursor, CURSOR_TTL);
    }

    private Boolean queryOrderExists(String orderNo) {
        var result = orderClient.exists(orderNo);
        return result == null ? null : result.data();
    }
}
