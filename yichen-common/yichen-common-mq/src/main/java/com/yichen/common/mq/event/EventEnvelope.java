package com.yichen.common.mq.event;

import java.time.Instant;
import java.util.UUID;

/**
 * 集成事件信封。统一带上 eventId（消费端幂等依据）、eventType（路由/过滤）、
 * bizKey（Kafka 分区键，保证同一订单的事件有序）。
 */
public record EventEnvelope(String eventId, String eventType, String bizKey, Instant occurredAt, Object payload) {

    public static EventEnvelope of(String eventType, String bizKey, Object payload) {
        return new EventEnvelope(UUID.randomUUID().toString(), eventType, bizKey, Instant.now(), payload);
    }
}
