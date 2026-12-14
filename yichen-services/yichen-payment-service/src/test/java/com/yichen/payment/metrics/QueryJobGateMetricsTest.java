package com.yichen.payment.metrics;

import static org.assertj.core.api.Assertions.assertThat;

import com.yichen.payment.job.QueryJobGate;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import org.junit.jupiter.api.Test;

class QueryJobGateMetricsTest {

    @Test
    void should_expose_paused_flag_as_one_and_zero() {
        QueryJobGate gate = new QueryJobGate();
        SimpleMeterRegistry registry = new SimpleMeterRegistry();

        new QueryJobGateMetrics(gate, registry);

        assertThat(registry.get("yichen_payment_query_job_paused").gauge().value())
                .isEqualTo(0d);

        gate.pause();

        // Gauge 直读门闩状态：没有刷新任务，所以注册完就是对的
        assertThat(registry.get("yichen_payment_query_job_paused").gauge().value())
                .isEqualTo(1d);

        gate.resume();

        assertThat(registry.get("yichen_payment_query_job_paused").gauge().value())
                .isEqualTo(0d);
    }

    @Test
    void should_expose_skipped_rounds_as_growing_counter() {
        QueryJobGate gate = new QueryJobGate();
        SimpleMeterRegistry registry = new SimpleMeterRegistry();

        new QueryJobGateMetrics(gate, registry);

        assertThat(registry.get("yichen_payment_query_job_skipped_rounds")
                        .gauge()
                        .value())
                .isEqualTo(0d);

        // 先让一轮正常跑完，再暂停：之后的轮次才该被挡
        assertThat(gate.tryEnter()).isTrue();
        gate.leave();
        gate.pause();
        assertThat(gate.tryEnter()).isFalse();

        assertThat(registry.get("yichen_payment_query_job_skipped_rounds")
                        .gauge()
                        .value())
                .isEqualTo(1d);

        gate.resume();
        assertThat(gate.tryEnter()).isTrue();
        gate.leave();

        // 恢复后不再累加：这个数只在"该跑却没跑"时涨，不是每轮都涨
        assertThat(registry.get("yichen_payment_query_job_skipped_rounds")
                        .gauge()
                        .value())
                .isEqualTo(1d);
    }

    @Test
    void should_expose_pause_duration_and_count() {
        QueryJobGate gate = new QueryJobGate();
        SimpleMeterRegistry registry = new SimpleMeterRegistry();

        new QueryJobGateMetrics(gate, registry);

        assertThat(registry.get("yichen_payment_query_job_pause_seconds")
                        .gauge()
                        .value())
                .isEqualTo(0d);
        assertThat(registry.get("yichen_payment_query_job_pause_count").gauge().value())
                .isEqualTo(0d);
        assertThat(registry.get("yichen_payment_query_job_last_pause_seconds")
                        .gauge()
                        .value())
                .isEqualTo(0d);

        gate.pause();

        // 刚暂停，秒数还是 0，但次数已经是 1
        assertThat(registry.get("yichen_payment_query_job_pause_count").gauge().value())
                .isEqualTo(1d);

        gate.resume();

        assertThat(registry.get("yichen_payment_query_job_pause_seconds")
                        .gauge()
                        .value())
                .isEqualTo(0d);
        assertThat(registry.get("yichen_payment_query_job_pause_count").gauge().value())
                .isEqualTo(1d);
    }
}
