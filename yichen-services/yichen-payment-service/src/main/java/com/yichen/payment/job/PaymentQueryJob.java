package com.yichen.payment.job;

import com.yichen.payment.channel.ChannelQueryGateway;
import com.yichen.payment.channel.ChannelTradeResult;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.service.PaymentPersistService;
import com.yichen.payment.service.PaymentService;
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
 * <p>只捞"建单已经超过 stale-minutes 仍待支付"的支付单——刚建的没必要查，
 * 用户可能正在收银台输密码。查到渠道已收款且金额一致，就复用回调那条路径推进支付单
 * （{@code applyChannelPaid} 里的条件更新保证和真回调撞车时只会有一次生效、只发一次事件）。
 *
 * <p>这一步同样能救"订单已被超时关单、钱却收了"：订单侧消费事件时发现已 CANCELLED，会自动建退款单。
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

    @Value("${yichen.payment.query.batch-size:50}")
    private int batchSize = 50;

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
        List<PaymentEntity> waiting = persistService.findStaleWaiting(staleMinutes, batchSize);
        if (waiting.isEmpty()) {
            return;
        }
        int paid = 0;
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
        log.info("主动查单完成 扫描={} 补单={}", waiting.size(), paid);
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
