package com.yichen.payment.dto;

/**
 * 一次僵尸单清理的结果。{@code skipped} 是"查了但决定不动"的数量——
 * 订单还在等付款、或订单服务不可用，都属于这类。
 */
public record ZombieCleanupResult(int scanned, int closed, int skipped, int failed) {}
