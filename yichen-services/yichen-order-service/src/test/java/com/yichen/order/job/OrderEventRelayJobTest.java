package com.yichen.order.job;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.common.mq.publisher.DomainEventPublisher;
import com.yichen.order.entity.OrderEventOutboxEntity;
import com.yichen.order.service.OrderEventOutboxService;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import java.time.LocalDateTime;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;

/**
 * 中继的四条底线：成功标 SENT、失败退避重试、到顶转 DEAD、一条失败不堵后面。
 *
 * <p>这些行为决定"事件会不会丢"，所以每条都单独钉；靠一个"大用例"覆盖的话，
 * 出错时看不出是"没标 SENT"还是"没退避"。
 */
class OrderEventRelayJobTest {

    private final OrderEventOutboxService outboxService = mock(OrderEventOutboxService.class);
    private final DomainEventPublisher publisher = mock(DomainEventPublisher.class);
    private final SimpleMeterRegistry registry = new SimpleMeterRegistry();
    private final OrderEventRelayJob job = new OrderEventRelayJob(outboxService, publisher, registry);

    @Test
    void should_mark_sent_when_publish_succeeds() {
        when(outboxService.findDue(anyInt())).thenReturn(List.of(event(1L, 0)));
        when(publisher.publishRaw(anyString(), anyString(), anyString(), anyLong()))
                .thenReturn(true);
        when(outboxService.markSent(1L)).thenReturn(true);

        job.relay();

        verify(outboxService).markSent(1L);
        verify(outboxService, never()).markFailed(anyLong(), anyInt(), any(), anyString(), eq(true));
        assertThat(registry.get("yichen_order_event_outbox_sent_total")
                        .counter()
                        .count())
                .isEqualTo(1.0);
    }

    @Test
    void should_backoff_and_increment_attempts_when_publish_fails() {
        when(outboxService.findDue(anyInt())).thenReturn(List.of(event(2L, 0)));
        when(publisher.publishRaw(anyString(), anyString(), anyString(), anyLong()))
                .thenReturn(false);

        job.relay();

        verify(outboxService).markFailed(eq(2L), eq(1), any(LocalDateTime.class), anyString(), eq(false));
        verify(outboxService, never()).markSent(anyLong());
        assertThat(registry.get("yichen_order_event_outbox_failed_total")
                        .counter()
                        .count())
                .isEqualTo(1.0);
    }

    @Test
    void should_mark_dead_after_max_attempts() {
        // 已经失败 4 次，这一次还是失败 → 第 5 次，转人工
        when(outboxService.findDue(anyInt())).thenReturn(List.of(event(3L, 4)));
        when(publisher.publishRaw(anyString(), anyString(), anyString(), anyLong()))
                .thenReturn(false);

        job.relay();

        verify(outboxService).markFailed(eq(3L), eq(5), any(LocalDateTime.class), anyString(), eq(true));
    }

    @Test
    void should_continue_with_next_event_when_one_fails() {
        when(outboxService.findDue(anyInt())).thenReturn(List.of(event(4L, 0), event(5L, 0)));
        when(publisher.publishRaw(anyString(), anyString(), anyString(), anyLong()))
                .thenReturn(false)
                .thenReturn(true);
        when(outboxService.markSent(5L)).thenReturn(true);

        job.relay();

        // 第一条失败没有中断整批，第二条照样投出去并标记
        verify(outboxService).markFailed(eq(4L), eq(1), any(LocalDateTime.class), anyString(), eq(false));
        verify(outboxService).markSent(5L);
    }

    @Test
    void should_not_double_count_when_another_instance_already_marked_sent() {
        when(outboxService.findDue(anyInt())).thenReturn(List.of(event(6L, 0)));
        when(publisher.publishRaw(anyString(), anyString(), anyString(), anyLong()))
                .thenReturn(true);
        // 另一个实例先把它标成 SENT 了，条件更新返回 0
        when(outboxService.markSent(6L)).thenReturn(false);

        job.relay();

        assertThat(registry.get("yichen_order_event_outbox_sent_total")
                        .counter()
                        .count())
                .isZero();
    }

    @Test
    void should_cap_backoff_at_five_minutes() {
        assertThat(OrderEventRelayJob.backoffSeconds(1)).isEqualTo(2);
        assertThat(OrderEventRelayJob.backoffSeconds(2)).isEqualTo(4);
        assertThat(OrderEventRelayJob.backoffSeconds(3)).isEqualTo(8);
        // 上限 300 秒：Kafka 挂久了不能把 attempts 白刷到顶
        assertThat(OrderEventRelayJob.backoffSeconds(9)).isEqualTo(300);
        assertThat(OrderEventRelayJob.backoffSeconds(20)).isEqualTo(300);
    }

    @Test
    void should_pass_the_stored_payload_through_unchanged() {
        OrderEventOutboxEntity stored = event(7L, 0);
        when(outboxService.findDue(anyInt())).thenReturn(List.of(stored));
        when(publisher.publishRaw(anyString(), anyString(), anyString(), anyLong()))
                .thenReturn(true);
        when(outboxService.markSent(anyLong())).thenReturn(true);

        job.relay();

        ArgumentCaptor<String> payload = ArgumentCaptor.forClass(String.class);
        verify(publisher).publishRaw(eq("yichen-order-created"), eq("OD-OUTBOX"), payload.capture(), anyLong());
        assertThat(payload.getValue()).isEqualTo(stored.getPayload());
    }

    private OrderEventOutboxEntity event(long id, int attempts) {
        OrderEventOutboxEntity entity = new OrderEventOutboxEntity();
        entity.setId(id);
        entity.setEventId("evt-" + id);
        entity.setTopic("yichen-order-created");
        entity.setBizKey("OD-OUTBOX");
        entity.setPayload("{\"eventId\":\"evt-" + id + "\"}");
        entity.setStatus(OrderEventOutboxService.STATUS_PENDING);
        entity.setAttempts(attempts);
        entity.setNextRetryTime(LocalDateTime.now());
        return entity;
    }
}
