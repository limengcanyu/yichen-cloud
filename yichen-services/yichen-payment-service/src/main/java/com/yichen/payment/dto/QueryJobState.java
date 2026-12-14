package com.yichen.payment.dto;

/**
 * 主动查单定时任务门闩的状态，给 {@code /internal/payments/query/job/*} 用。
 *
 * @param paused 是否处于暂停状态
 * @param running 是否有一轮正在跑
 * @param skippedRounds 累计被门闩挡住的定时轮次数
 */
public record QueryJobState(boolean paused, boolean running, long skippedRounds) {}
