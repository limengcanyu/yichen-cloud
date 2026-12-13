package com.yichen.payment.service;

import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.payment.channel.ChannelQueryGateway;
import com.yichen.payment.channel.ChannelTradeResult;
import com.yichen.payment.entity.PaymentEntity;
import java.time.Duration;
import java.time.LocalDateTime;
import java.util.List;
import java.util.Optional;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;

/**
 * 主动查单的执行体：回调是"对方来告诉你"，会丢；查单是"我去问对方"，不会丢。
 *
 * <p>单独抽出来，是因为定时任务 {@code PaymentQueryJob} 带 {@code @ConditionalOnProperty}——
 * 关掉定时任务后，运维还想手工跑一轮排障；验证脚本也需要"立刻跑一轮"而不是等 60 秒。
 * 和 {@code RefundRetryRunner} 同一个理由：只有一条路径，才不会两处跑偏。
 *
 * <p>只捞"建单已经超过 stale-minutes 仍待支付"的支付单——刚建的没必要查，用户可能正在收银台
 * 输密码；同时只捞 max-age-minutes 以内的——订单 15 分钟就超时关单了，更老的问了也没意义。
 *
 * <p><b>已关闭（CLOSED）的支付单也在扫描范围内</b>。关单时虽然问过渠道、当时确实没收到钱，
 * 但用户之后仍可能付款（收银台没关、渠道延迟）。只扫 WAIT_PAY 等于把这笔钱彻底忘掉。
 *
 * <p><b>为什么从最新的单开始查，还要在一轮里翻页</b>：原来是 {@code orderByAsc(id) + limit 50}。
 * 库里积压 1784 条待支付单时（其中 1779 条是"订单早取消、支付单没关"的僵尸），新单排在第
 * 1784 位，每轮捞到的都是同一批最老的单，回调真丢了也永远补不上——这一条丢的就是用户的钱。
 * 改成倒序 + 单轮翻页：最新单立刻进第一批，窗口内的单在一轮里全部走一遍。
 */
@Service
public class PaymentQueryRunner {

    private static final Logger log = LoggerFactory.getLogger(PaymentQueryRunner.class);

    /** 扫到哪儿了。存 Redis 而不是内存：重启后从头再来会让渠道慢的时候反复查同一批最老的单 */
    static final String CURSOR_KEY = "yichen:payment:query:cursor";

    /** 主动查单窗口才 30 分钟，游标放一天足够——过期等于"从头开始"，不会出错 */
    private static final Duration CURSOR_TTL = Duration.ofDays(1);

    private final PaymentPersistService persistService;
    private final PaymentService paymentService;
    private final ChannelQueryGateway queryGateway;
    private final RedisCacheHelper cacheHelper;

    private final long staleMinutes;
    private final long maxAgeMinutes;
    private final int batchSize;
    private final int maxBatches;
    private final long maxDurationMillis;
    private final String defaultChannel;

    public PaymentQueryRunner(
            PaymentPersistService persistService,
            PaymentService paymentService,
            ChannelQueryGateway queryGateway,
            RedisCacheHelper cacheHelper,
            @Value("${yichen.payment.query.stale-minutes:2}") long staleMinutes,
            @Value("${yichen.payment.query.max-age-minutes:30}") long maxAgeMinutes,
            @Value("${yichen.payment.query.batch-size:50}") int batchSize,
            @Value("${yichen.payment.query.max-batches:10}") int maxBatches,
            @Value("${yichen.payment.query.max-duration-millis:20000}") long maxDurationMillis,
            @Value("${yichen.payment.query.default-channel:mock}") String defaultChannel) {
        this.persistService = persistService;
        this.paymentService = paymentService;
        this.queryGateway = queryGateway;
        this.cacheHelper = cacheHelper;
        this.staleMinutes = staleMinutes;
        this.maxAgeMinutes = maxAgeMinutes;
        this.batchSize = batchSize;
        this.maxBatches = maxBatches;
        this.maxDurationMillis = maxDurationMillis;
        this.defaultChannel = defaultChannel;
    }

    /** 一轮的结果。{@code truncated} 表示被时间预算提前掐断，剩下的留给下一轮 */
    public record Summary(int scanned, int paid, boolean truncated) {}

    public Summary runOnce() {
        long budgetEnd = System.currentTimeMillis() + maxDurationMillis;
        Cursor saved = loadCursor();
        // 游标和排序键同构：排序是 (create_time asc, id asc)，翻页就必须带上 create_time
        LocalDateTime afterCreateTime = saved == null ? null : saved.createTime();
        long afterId = saved == null ? 0L : saved.id();
        int scanned = 0;
        int paid = 0;
        for (int batch = 0; batch < maxBatches; batch++) {
            List<PaymentEntity> waiting =
                    persistService.findStaleWaiting(staleMinutes, maxAgeMinutes, afterCreateTime, afterId, batchSize);
            if (waiting.isEmpty()) {
                // 扫到底了：下一轮重新从头开始
                clearCursor();
                break;
            }
            // 本批"连续成功"到哪儿。失败之后就停止推进，让下一轮从失败那条重来——
            // 越过去等于把这条永久丢掉（和库存对账的水位规则一样）
            PaymentEntity advanced = null;
            boolean blocked = false;
            for (PaymentEntity payment : waiting) {
                // 每一条之前检查预算，不是一批之后
                if (System.currentTimeMillis() >= budgetEnd) {
                    saveCursor(advanced);
                    log.warn("主动查单超出时间预算，剩余留给下一轮 已扫描={} 已补单={}", scanned, paid);
                    return new Summary(scanned, paid, true);
                }
                scanned++;
                try {
                    if (queryAndApply(payment)) {
                        paid++;
                    }
                    if (!blocked) {
                        advanced = payment;
                    }
                } catch (RuntimeException ex) {
                    // 单笔异常不影响同批后面的单，但游标停在这条之前，下一轮会重试它
                    blocked = true;
                    log.warn("主动查单处理失败 paymentNo={}", payment.getPaymentNo(), ex);
                }
            }
            PaymentEntity last = waiting.get(waiting.size() - 1);
            boolean reachedEnd = waiting.size() < batchSize || last.getCreateTime() == null || last.getId() == null;
            if (reachedEnd && !blocked) {
                clearCursor();
                break;
            }
            saveCursor(advanced);
            if (blocked) {
                log.warn("主动查单本批有失败，游标停在该条之前 已扫描={} 已补单={}", scanned, paid);
                break;
            }
            if (reachedEnd) {
                break;
            }
            afterCreateTime = last.getCreateTime();
            afterId = last.getId();
        }
        if (scanned > 0) {
            log.info("主动查单完成 扫描={} 补单={}", scanned, paid);
        }
        return new Summary(scanned, paid, false);
    }

    /** 游标：上次处理到哪一条（按 create_time、id 排序） */
    record Cursor(LocalDateTime createTime, long id) {}

    private Cursor loadCursor() {
        return cacheHelper
                .get(CURSOR_KEY, String.class)
                .map(raw -> {
                    int bar = raw.indexOf('|');
                    if (bar <= 0) {
                        log.warn("主动查单游标格式不对，从头开始 raw={}", raw);
                        return null;
                    }
                    try {
                        return new Cursor(
                                LocalDateTime.parse(raw.substring(0, bar)), Long.parseLong(raw.substring(bar + 1)));
                    } catch (RuntimeException ex) {
                        log.warn("主动查单游标解析失败，从头开始 raw={}", raw, ex);
                        return null;
                    }
                })
                .orElse(null);
    }

    /** advanced 为 null 表示这一轮没有前进，保留旧游标不动 */
    private void saveCursor(PaymentEntity advanced) {
        if (advanced == null || advanced.getCreateTime() == null || advanced.getId() == null) {
            return;
        }
        cacheHelper.set(CURSOR_KEY, advanced.getCreateTime() + "|" + advanced.getId(), CURSOR_TTL);
    }

    private void clearCursor() {
        cacheHelper.delete(CURSOR_KEY);
    }

    private boolean queryAndApply(PaymentEntity payment) {
        Optional<ChannelTradeResult> result = queryGateway.queryPaid(payment.getPaymentNo());
        if (result.isEmpty() || !result.get().paid()) {
            return false;
        }
        ChannelTradeResult trade = result.get();
        if (trade.amount() == null || trade.amount().compareTo(payment.getAmount()) != 0) {
            // 渠道金额与支付单不一致：宁可不动，也不能按错的金额把订单判成已支付
            log.error(
                    "主动查单金额不一致，跳过 paymentNo={} paymentAmount={} channelAmount={}",
                    payment.getPaymentNo(),
                    payment.getAmount(),
                    trade.amount());
            return false;
        }
        String channel = payment.getChannel() == null ? defaultChannel : payment.getChannel();
        boolean duplicated = paymentService
                .applyChannelPaid(channel, payment.getPaymentNo(), trade.tradeNo(), trade.amount())
                .duplicated();
        if (!duplicated) {
            log.warn(
                    "回调未到达，主动查单补成已支付 paymentNo={} orderNo={} channel={} tradeNo={}",
                    payment.getPaymentNo(),
                    payment.getOrderNo(),
                    channel,
                    trade.tradeNo());
        }
        return !duplicated;
    }
}
