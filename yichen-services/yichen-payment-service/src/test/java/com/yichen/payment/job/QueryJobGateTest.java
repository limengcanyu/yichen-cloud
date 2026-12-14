package com.yichen.payment.job;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicLong;
import org.junit.jupiter.api.Test;

class QueryJobGateTest {

    @Test
    void should_skip_rounds_while_paused() {
        QueryJobGate gate = new QueryJobGate();

        assertThat(gate.tryEnter()).isTrue();
        gate.leave();

        assertThat(gate.pause()).isTrue();
        assertThat(gate.isPaused()).isTrue();

        assertThat(gate.tryEnter()).isFalse();
        assertThat(gate.tryEnter()).isFalse();
        assertThat(gate.skippedRounds()).isEqualTo(2);
        assertThat(gate.isRunning()).isFalse();
    }

    @Test
    void should_let_rounds_in_after_resume() {
        QueryJobGate gate = new QueryJobGate();
        gate.pause();
        gate.tryEnter();
        long skipped = gate.skippedRounds();

        gate.resume();

        assertThat(gate.isPaused()).isFalse();
        assertThat(gate.tryEnter()).isTrue();
        gate.leave();
        // 恢复之后不再累计跳过
        assertThat(gate.skippedRounds()).isEqualTo(skipped);
    }

    @Test
    void should_wait_for_running_round_when_pausing() throws Exception {
        QueryJobGate gate = new QueryJobGate();
        // 模拟一轮正在跑：放它进去，不 leave
        assertThat(gate.tryEnter()).isTrue();

        AtomicBoolean pausedReturned = new AtomicBoolean(false);
        AtomicLong parkedAfterMillis = new AtomicLong(-1L);
        long start = System.currentTimeMillis();
        Thread pauser = new Thread(() -> {
            boolean parked = gate.pause();
            parkedAfterMillis.set(System.currentTimeMillis() - start);
            pausedReturned.set(parked);
        });
        pauser.start();

        // 这一轮不结束时 pause() 必须卡住：它是"定时任务推游标的唯一入口"
        Thread.sleep(300L);
        assertThat(pausedReturned.get()).isFalse();
        assertThat(gate.isPaused()).isTrue();

        gate.leave();
        pauser.join(5_000L);

        assertThat(pausedReturned.get()).isTrue();
        assertThat(parkedAfterMillis.get()).isGreaterThanOrEqualTo(300L);
        assertThat(gate.tryEnter()).isFalse();
    }

    @Test
    void should_not_allow_two_rounds_at_once() {
        QueryJobGate gate = new QueryJobGate();

        assertThat(gate.tryEnter()).isTrue();
        // 上一轮还没收尾：这一轮直接跳过，不排队（排队会让 fixedDelay 越积越多）
        assertThat(gate.tryEnter()).isFalse();
        gate.leave();
        assertThat(gate.tryEnter()).isTrue();
    }
}
