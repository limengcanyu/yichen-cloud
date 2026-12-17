package com.yichen.payment.service;

import java.math.BigDecimal;
import java.util.Map;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicInteger;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.core.env.Environment;
import org.springframework.stereotype.Component;

/**
 * 模拟退款渠道。默认永远成功；把 {@code yichen.refund.mock-fail-times} 调大可以让前 N 次失败，
 * 用来验证「失败 → 计数 → 定时重试 → 成功」这条链真的能走通。
 *
 * <p>同时实现 {@link RefundQueryGateway}：渠道侧受理就记一笔账，之后可以被 {@code RefundQueryRunner} 查到。
 * 记账必须发生在"慢返回"之前——渠道一旦受理，钱就动了，后面的延迟只是我们没听到回音；
 * 先 sleep 后记账的话，超时打断时账本里会没有这笔，模拟出来的 {@code UNKNOWN} 就永远只是
 * "渠道没受理"，退款自动查单能定性这件事压根验证不到。
 */
@Component
public class MockRefundGateway implements RefundGateway, RefundQueryGateway {

    private static final Logger log = LoggerFactory.getLogger(MockRefundGateway.class);

    private final AtomicInteger calls = new AtomicInteger();

    /** 渠道侧账本：refundNo -> 退款结果。进程重启即清空，等于渠道把账清了，查单会回"查不到" */
    private final Map<String, RefundTrade> trades = new ConcurrentHashMap<>();

    private final Environment environment;

    public MockRefundGateway(Environment environment) {
        this.environment = environment;
    }

    @Override
    public void refund(String refundNo, String paymentNo, BigDecimal amount) {
        // 两个开关都每请求现读 Environment：Nacos 改完立刻生效，验证脚本才能在运行中
        // 制造"渠道慢"和"渠道失败"，不用重启
        int mockFailTimes = environment.getProperty("yichen.refund.mock-fail-times", Integer.class, 0);
        long mockDelayMillis = environment.getProperty("yichen.refund.mock-delay-millis", Long.class, 0L);
        int call = calls.incrementAndGet();
        if (call <= mockFailTimes) {
            // 渠道拒绝：钱没动，不记账
            throw new IllegalStateException("模拟渠道退款失败（第 " + call + " 次）");
        }
        RefundTrade trade = new RefundTrade(
                "MOCKR"
                        + UUID.randomUUID()
                                .toString()
                                .replace("-", "")
                                .substring(0, 16)
                                .toUpperCase(),
                amount,
                true);
        // 受理即入账：这之后就算调用方超时、线程被打断，渠道侧也已经有这笔退款了
        trades.put(refundNo, trade);
        if (mockDelayMillis > 0) {
            log.warn("模拟渠道退款延迟 {} ms（验证调用方超时用） refundNo={} 已入账 tradeNo={}", mockDelayMillis, refundNo, trade.tradeNo());
            try {
                Thread.sleep(mockDelayMillis);
            } catch (InterruptedException ex) {
                // 被打断只代表"这次调用没拿到回音"，钱已经在账上了
                Thread.currentThread().interrupt();
                throw new IllegalStateException("渠道调用被中断", ex);
            }
        }
        log.info("渠道退款成功 refundNo={} paymentNo={} amount={} tradeNo={}", refundNo, paymentNo, amount, trade.tradeNo());
    }

    @Override
    public Optional<RefundTrade> queryRefund(String refundNo) {
        return Optional.ofNullable(trades.get(refundNo));
    }

    /** 渠道侧直接落一笔退款结论，给验证脚本造场景用（真实项目没有） */
    public RefundTrade seed(String refundNo, BigDecimal amount, boolean success) {
        RefundTrade trade = new RefundTrade(
                "MOCKR"
                        + UUID.randomUUID()
                                .toString()
                                .replace("-", "")
                                .substring(0, 16)
                                .toUpperCase(),
                amount,
                success);
        trades.put(refundNo, trade);
        log.info("渠道侧写入退款结论 refundNo={} success={} tradeNo={}", refundNo, success, trade.tradeNo());
        return trade;
    }

    /** 运维/脚本用来核对渠道侧账本，不走查询开关 */
    public Optional<RefundTrade> find(String refundNo) {
        return Optional.ofNullable(trades.get(refundNo));
    }

    /** 账本条数，脚本核对"渠道确实记上了"用 */
    public int tradeCount() {
        return trades.size();
    }
}
