package com.yichen.payment.service;

import java.util.Optional;

/**
 * 退款查单接口。和 {@code ChannelQueryGateway} 对称：付款侧超时能主动问渠道，退款侧原来不能。
 *
 * <p>为什么必须单独一个接口而不是给 {@link RefundGateway#refund} 加返回值：
 * 退款调用超时的时候，返回值根本到不了我们手上（线程被打断），能依靠的只有"事后去问"。
 * 所以渠道必须在受理时自己记账，查询是独立的一次调用。
 *
 * <p>返回 {@link Optional#empty()} 表示渠道侧查不到这笔退款：可能是还没落库，也可能已被清账。
 * 调用方**不能**把它当成"没退成"，那会导致重复退款。
 */
public interface RefundQueryGateway {

    Optional<RefundTrade> queryRefund(String refundNo);
}
