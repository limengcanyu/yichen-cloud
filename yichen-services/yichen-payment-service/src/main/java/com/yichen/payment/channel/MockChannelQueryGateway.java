package com.yichen.payment.channel;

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
 * 模拟渠道的"商户后台"。真实实现是调渠道的查单接口（微信 /pay/orderquery、支付宝 /trade/query），
 * 这里用一张内存表代替：{@link #confirmPaid} 相当于"用户在渠道那边真的付了款"，
 * 之后的回调是否会到达由测试自己决定——这正好能构造"付了钱但回调丢了"的场景。
 *
 * <p>{@code yichen.payment.mock-query-delay-millis} 可以让每次查单慢下来，用来验证
 * "渠道变慢时主动查单还守不守时间预算"。每请求现读 {@link Environment}，Nacos 改完立刻生效，
 * 验证脚本才能在运行中制造慢查询而不用重启。
 */
@Component
public class MockChannelQueryGateway implements ChannelQueryGateway {

    private static final Logger log = LoggerFactory.getLogger(MockChannelQueryGateway.class);

    private final Map<String, ChannelTradeResult> trades = new ConcurrentHashMap<>();

    /**
     * 每个支付单被查过几次。查单在渠道返回"没付"时不改任何状态，库里没有痕迹——
     * 想知道"预算不够时哪一批单被跳过了"，只能靠渠道这边记一笔。
     */
    private final Map<String, AtomicInteger> queryCounts = new ConcurrentHashMap<>();

    private final Environment environment;

    public MockChannelQueryGateway(Environment environment) {
        this.environment = environment;
    }

    /** 模拟用户在渠道侧完成付款，返回渠道流水号 */
    public ChannelTradeResult confirmPaid(String paymentNo, BigDecimal amount) {
        ChannelTradeResult trade = new ChannelTradeResult(
                "MOCKQ"
                        + UUID.randomUUID()
                                .toString()
                                .replace("-", "")
                                .substring(0, 16)
                                .toUpperCase(),
                amount,
                true);
        trades.put(paymentNo, trade);
        log.info("模拟渠道侧收款成功 paymentNo={} tradeNo={} amount={}", paymentNo, trade.tradeNo(), amount);
        return trade;
    }

    @Override
    public Optional<ChannelTradeResult> queryPaid(String paymentNo) {
        queryCounts.computeIfAbsent(paymentNo, k -> new AtomicInteger()).incrementAndGet();
        long delayMillis = environment.getProperty("yichen.payment.mock-query-delay-millis", Long.class, 0L);
        if (delayMillis > 0) {
            try {
                Thread.sleep(delayMillis);
            } catch (InterruptedException ex) {
                Thread.currentThread().interrupt();
                throw new IllegalStateException("查单被中断", ex);
            }
        }
        return Optional.ofNullable(trades.get(paymentNo));
    }

    /** 每个支付单被查了几次，验证"预算不够时跳过了哪一批"用 */
    public Map<String, Integer> queryCounts() {
        Map<String, Integer> snapshot = new ConcurrentHashMap<>();
        queryCounts.forEach((k, v) -> snapshot.put(k, v.get()));
        return snapshot;
    }

    public void resetQueryCounts() {
        queryCounts.clear();
    }

    /** 运维/脚本用来核对渠道侧记录，刻意不走 {@link #queryPaid} 的延迟开关 */
    public Optional<ChannelTradeResult> find(String paymentNo) {
        return Optional.ofNullable(trades.get(paymentNo));
    }
}
