package com.yichen.order.job;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.order.service.OrderEventOutboxService;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import java.time.Duration;
import java.time.LocalDateTime;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.core.env.Environment;
import org.springframework.mock.env.MockEnvironment;

/**
 * 清理任务只删"已投递且过期"的行，删多了就是真丢事件。
 *
 * <p>这组用例钉三件事：删什么（SENT + 过期）、删多少（按批、有上限）、读不到配置时还能跑。
 */
class OrderEventOutboxCleanupJobTest {

    private final OrderEventOutboxService service = mock(OrderEventOutboxService.class);
    private final SimpleMeterRegistry registry = new SimpleMeterRegistry();

    private OrderEventOutboxCleanupJob job(Environment environment) {
        return new OrderEventOutboxCleanupJob(service, environment, registry);
    }

    private OrderEventOutboxCleanupJob job(Duration retention) {
        MockEnvironment environment = new MockEnvironment();
        environment.setProperty(OrderEventOutboxCleanupJob.RETENTION_PROPERTY, retention.toString());
        return job(environment);
    }

    @Test
    void should_pass_retention_as_cutoff() {
        when(service.deleteSentBefore(any(), anyInt())).thenReturn(0);
        OrderEventOutboxCleanupJob job = job(Duration.ofDays(7));

        LocalDateTime before = LocalDateTime.now().minusDays(7);
        job.runCleanup(job.retention(), 3);
        LocalDateTime after = LocalDateTime.now().minusDays(7);

        ArgumentCaptor<LocalDateTime> cutoff = ArgumentCaptor.forClass(LocalDateTime.class);
        verify(service).deleteSentBefore(cutoff.capture(), eq(OrderEventOutboxCleanupJob.BATCH_SIZE));
        // 保留期必须真的被用来算截止时间，否则"过期"就成了"全删"
        assertThat(cutoff.getValue()).isBetween(before.minusSeconds(1), after.plusSeconds(1));
    }

    @Test
    void should_stop_when_batch_not_full() {
        when(service.deleteSentBefore(any(), anyInt())).thenReturn(OrderEventOutboxCleanupJob.BATCH_SIZE, 300);

        int total = job(Duration.ofDays(7)).runCleanup(Duration.ofDays(7), 5);

        // 第二批只有 300 行，说明已经删干净了，不该再白跑第三批
        assertThat(total).isEqualTo(OrderEventOutboxCleanupJob.BATCH_SIZE + 300);
        verify(service, times(2)).deleteSentBefore(any(), anyInt());
    }

    @Test
    void should_respect_max_batches() {
        when(service.deleteSentBefore(any(), anyInt())).thenReturn(OrderEventOutboxCleanupJob.BATCH_SIZE);

        int total = job(Duration.ofDays(7)).runCleanup(Duration.ofDays(7), 3);

        // 积压无限时靠上限收手，否则一条 DELETE 循环会把调度线程占住
        assertThat(total).isEqualTo(OrderEventOutboxCleanupJob.BATCH_SIZE * 3);
        verify(service, times(3)).deleteSentBefore(any(), anyInt());
    }

    @Test
    void should_survive_delete_failure() {
        when(service.deleteSentBefore(any(), anyInt())).thenThrow(new IllegalStateException("锁等待超时"));

        int total = job(Duration.ofDays(7)).runCleanup(Duration.ofDays(7), 5);

        // 删不动不是业务错误：保留期还在，下一轮再来
        assertThat(total).isZero();
        verify(service, times(1)).deleteSentBefore(any(), anyInt());
    }

    @Test
    void should_fall_back_to_default_when_property_missing() {
        MockEnvironment environment = new MockEnvironment();

        assertThat(job(environment).retention()).isEqualTo(OrderEventOutboxCleanupJob.DEFAULT_RETENTION);
    }

    @Test
    void should_fall_back_to_default_when_property_invalid() {
        MockEnvironment environment = new MockEnvironment();
        environment.setProperty(OrderEventOutboxCleanupJob.RETENTION_PROPERTY, "0s");

        // 0 秒等于"全删"，绝不能当成合法配置
        assertThat(job(environment).retention()).isEqualTo(OrderEventOutboxCleanupJob.DEFAULT_RETENTION);
    }

    @Test
    void should_count_cleaned_rows() {
        when(service.deleteSentBefore(any(), anyInt())).thenReturn(400, 0);

        job(Duration.ofDays(7)).runCleanup(Duration.ofDays(7), 5);

        assertThat(registry.get("yichen_order_event_outbox_cleaned_total")
                        .counter()
                        .count())
                .isEqualTo(400.0);
    }
}
