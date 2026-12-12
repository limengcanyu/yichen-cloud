package com.yichen.payment.job;

import com.yichen.payment.channel.ChannelQueryGateway;
import com.yichen.payment.channel.ChannelTradeResult;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.service.PaymentPersistService;
import com.yichen.payment.service.PaymentService;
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
 * 主动查单：回调是"对方来告诉你"，会丢；查单是"我去问对方"，不会丢。
 *
 * <p>只捞"建单已经超过 stale-minutes 仍待支付"的支付单——刚建的没必要查，用户可能正在收银台
 * 输密码；同时只捞 max-age-minutes 以内的——订单 15 分钟就超时关单了，更老的问了也没意义。
 *
 * <p>查到渠道已收款且金额一致，就复用回调那条路径推进支付单（{@code applyChannelPaid} 里的
 * 条件更新保证和真回调撞车时只会有一次生效、只发一次事件）。
 *
 * <p>这一步同样能救"订单已被超时关单、钱却收了"：订单侧消费事件时发现已 CANCELLED，会自动建退款单。
 *
 * <p><b>已关闭（CLOSED）的支付单也在扫描范围内</b>。关单时虽然问过渠道、当时确实没收到钱，
 * 但用户之后仍可能付款（收银台没关、渠道延迟）。只扫 WAIT_PAY 等于把这笔钱彻底忘掉。
 *
 * <p><b>为什么从最新的单开始查，还要在一轮里翻页</b>：原来是 {@code orderByAsc(id) + limit 50}。
 * 库里积压 1784 条待支付单时（其中 1779 条是"订单早取消、支付单没关"的僵尸），新单排在第
 * 1784 位，每轮捞到的都是同一批最老的单，回调真丢了也永远补不上——这一条丢的就是用户的钱。
 * 改成倒序 + 单轮翻页：最新单立刻进第一批，窗口内的单在一轮里全部走一遍。
 */
@Component
@ConditionalOnProperty(prefix = "yichen.payment.query", name = "enabled", havingValue = "true", matchIfMissing = true)
public class PaymentQueryJob {

    private static final Logger log = LoggerFactory.getLogger(PaymentQueryJob.class);

    private final PaymentPersistService persistService;
    private final PaymentService paymentService;
    private final ChannelQueryGateway queryGateway;

    @Value("${yichen.payment.query.stale-minutes:2}")
    private long staleMinutes = 2L;

    /** 超过这个年龄的待支付单不再问——订单早就超时关单了，问了也是白打渠道接口 */
    @Value("${yichen.payment.query.max-age-minutes:30}")
    private long maxAgeMinutes = 30L;

    @Value("${yichen.payment.query.batch-size:50}")
    private int batchSize = 50;

    /** 一轮最多翻几页。窗口内的单正常远小于这个数，超了说明单量异常，留给下一轮 */
    @Value("${yichen.payment.query.max-batches:10}")
    private int maxBatches = 10;

    @Value("${yichen.payment.query.max-duration-millis:20000}")
    private long maxDurationMillis = 20_000L;

    /** 支付单上没记渠道时（本地建单不带渠道）用哪个渠道去查 */
    @Value("${yichen.payment.query.default-channel:mock}")
    private String defaultChannel = "mock";

    public PaymentQueryJob(
            PaymentPersistService persistService, PaymentService paymentService, ChannelQueryGateway queryGateway) {
        this.persistService = persistService;
        this.paymentService = paymentService;
        this.queryGateway = queryGateway;
    }

    @Scheduled(
            initialDelayString = "${yichen.payment.query.initial-delay:45s}",
            fixedDelayString = "${yichen.payment.query.interval:60s}")
    public void queryWaitingPayments() {
        long budgetEnd = System.currentTimeMillis() + maxDurationMillis;
        // 游标和排序键同构：排序是 (create_time desc, id desc)，翻页就必须带上 create_time
        LocalDateTime beforeCreateTime = null;
        long beforeId = 0L;
        int scanned = 0;
        int paid = 0;
        for (int batch = 0; batch < maxBatches; batch++) {
            List<PaymentEntity> waiting =
                    persistService.findStaleWaiting(staleMinutes, maxAgeMinutes, beforeCreateTime, beforeId, batchSize);
            if (waiting.isEmpty()) {
                break;
            }
            scanned += waiting.size();
            for (PaymentEntity payment : waiting) {
                try {
                    if (queryAndApply(payment)) {
                        paid++;
                    }
                } catch (RuntimeException ex) {
                    // 单笔异常不影响整批，下一轮还会捞到
                    log.warn("主动查单处理失败 paymentNo={}", payment.getPaymentNo(), ex);
                }
            }
            PaymentEntity last = waiting.get(waiting.size() - 1);
            if (waiting.size() < batchSize || last.getCreateTime() == null || last.getId() == null) {
                break;
            }
            beforeCreateTime = last.getCreateTime();
            beforeId = last.getId();
            if (System.currentTimeMillis() >= budgetEnd) {
                log.warn("主动查单超出单次时间预算，剩余留给下一轮 已扫描={} 已补单={}", scanned, paid);
                break;
            }
        }
        if (scanned > 0) {
            log.info("主动查单完成 扫描={} 补单={}", scanned, paid);
        }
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
