package com.yichen.inventory.dto;

/**
 * 一轮库存对账的结果。手动触发接口直接返回它，运维能一眼看出
 * "扫了多少、回补了多少、因为查不到订单跳过了多少"。
 */
public record ReconcileResult(int scanned, int reconciled, int skipped) {}
