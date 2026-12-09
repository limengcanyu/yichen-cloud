package com.yichen.payment.channel;

import java.util.Optional;

/**
 * 渠道查单接口。回调会丢（对方重试耗尽、网络、对方故障），主动查单是最后一道兜底：
 * 与其相信"没收到回调就是没付钱"，不如直接问渠道"这单到底付了没有"。
 *
 * <p>返回 {@link Optional#empty()} 表示渠道侧没有这笔交易（用户根本没去付）。
 */
public interface ChannelQueryGateway {

    Optional<ChannelTradeResult> queryPaid(String paymentNo);
}
