package com.yichen.payment.channel;

import java.math.BigDecimal;
import java.util.Map;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Component;

/**
 * 模拟渠道的"商户后台"。真实实现是调渠道的查单接口（微信 /pay/orderquery、支付宝 /trade/query），
 * 这里用一张内存表代替：{@link #confirmPaid} 相当于"用户在渠道那边真的付了款"，
 * 之后的回调是否会到达由测试自己决定——这正好能构造"付了钱但回调丢了"的场景。
 */
@Component
public class MockChannelQueryGateway implements ChannelQueryGateway {

    private static final Logger log = LoggerFactory.getLogger(MockChannelQueryGateway.class);
    private final Map<String, ChannelTradeResult> trades = new ConcurrentHashMap<>();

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
        return Optional.ofNullable(trades.get(paymentNo));
    }

    public Optional<ChannelTradeResult> find(String paymentNo) {
        return queryPaid(paymentNo);
    }
}
