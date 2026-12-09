package com.yichen.payment.channel;

import java.math.BigDecimal;

/**
 * 渠道侧的支付结果快照。主动查单拿到的就是它：是否已支付、渠道流水号、渠道实收金额。
 */
public record ChannelTradeResult(String tradeNo, BigDecimal amount, boolean paid) {
}
