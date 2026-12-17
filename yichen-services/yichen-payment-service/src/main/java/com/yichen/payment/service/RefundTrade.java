package com.yichen.payment.service;

import java.math.BigDecimal;

/**
 * 渠道侧的退款结果快照。主动查单拿到的就是它：这笔退款到底退成了没有、渠道流水号、渠道实退金额。
 *
 * <p>{@code success=false} 表示渠道明确回了"退款失败/已冲正"——这是确定答案，可以落成 FAILED。
 * 渠道那边根本没有这笔记录时不要用 {@code success=false} 表达，那是 {@link java.util.Optional#empty()}：
 * "查不到"不等于"没退成"。
 */
public record RefundTrade(String tradeNo, BigDecimal amount, boolean success) {}
