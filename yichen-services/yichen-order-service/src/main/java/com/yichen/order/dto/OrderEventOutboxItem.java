package com.yichen.order.dto;

import java.time.LocalDateTime;

/**
 * outbox 里一条事件的对外视图。刻意不带 payload（可能是几十 KB），
 * 排查要看的是"哪一单、试了几次、为什么失败、下次什么时候"。
 */
public record OrderEventOutboxItem(
        String eventId, String orderNo, String status, int attempts, String lastError, LocalDateTime nextRetryTime) {}
