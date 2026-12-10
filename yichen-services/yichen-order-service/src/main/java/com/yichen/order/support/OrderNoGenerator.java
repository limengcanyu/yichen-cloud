package com.yichen.order.support;

import java.time.LocalDateTime;
import java.time.format.DateTimeFormatter;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * 订单号 = {@code OD} + 秒级时间 + 2 位节点号 + 4 位秒内序列，例如 {@code OD20261210110722060142}。
 *
 * <p>早期是"时间 + 4 位随机数"。压测 20 并发抢 5 件时，同一秒落了 5 个订单，
 * 随机数撞了一次：唯一索引 {@code uk_order_no} 报 DuplicateKey，整单 500，
 * 还得把刚扣掉的库存回滚回去——一次撞号等于白扣一次库存。
 * 随机数在并发下本来就靠不住，改成"节点号 + 秒内自增"：同一实例同一秒内绝不会重复。
 *
 * <p>已知边界：多实例部署靠节点号区分，节点号取主机名哈希的后两位，
 * 两个实例有 1% 概率取到同一个号——真要横向扩容，这一步应换成 Redis 号段或 Snowflake。
 */
public final class OrderNoGenerator {

    private static final DateTimeFormatter FORMATTER = DateTimeFormatter.ofPattern("yyyyMMddHHmmss");

    /** 秒内序列，1 万/秒的容量，超出才回绕。订单号长度仍不超过表字段的 32 位 */
    private static final AtomicInteger SEQUENCE = new AtomicInteger();

    private static final int SEQUENCE_MOD = 10000;

    private static final String NODE = nodeId();

    private OrderNoGenerator() {}

    public static String next() {
        int sequence = Math.floorMod(SEQUENCE.getAndIncrement(), SEQUENCE_MOD);
        return "OD" + FORMATTER.format(LocalDateTime.now()) + NODE + String.format("%04d", sequence);
    }

    /** 容器里 HOSTNAME 是容器 ID，本机跑时退回 local，保证同一实例内恒定 */
    private static String nodeId() {
        String host = System.getenv("HOSTNAME");
        if (host == null || host.isBlank()) {
            host = "local";
        }
        return String.format("%02d", Math.floorMod(host.hashCode(), 100));
    }
}
