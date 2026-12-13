package com.yichen.payment.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.payment.entity.RefundEntity;
import java.math.BigDecimal;
import java.util.List;
import org.junit.jupiter.api.Test;

/**
 * 退款重试执行体：没单子就不调用；单笔失败不能拖垮整批；预算要按条检查。
 *
 * <p>选单排序（按 update_time 而不是 id）不在这里断——那是 SQL 行为，
 * 用真实库跑 {@code scripts/verify-refund-retry-fairness.py} 才验得准。
 * 这里只保证参数传对、预算与失败隔离成立。
 */
class RefundRetryRunnerTest {

    private static final int MIN_GAP_SECONDS = 7;

    private final RefundPersistService persistService = mock(RefundPersistService.class);
    private final RefundService refundService = mock(RefundService.class);

    private RefundRetryRunner runner(long budgetMillis) {
        return new RefundRetryRunner(persistService, refundService, budgetMillis, MIN_GAP_SECONDS);
    }

    private RefundEntity refund(String refundNo) {
        RefundEntity refund = new RefundEntity();
        refund.setRefundNo(refundNo);
        refund.setOrderNo("ORD-" + refundNo);
        refund.setAmount(new BigDecimal("1.00"));
        refund.setStatus("REQUIRED");
        refund.setAttempts(0);
        return refund;
    }

    @Test
    void skipsWhenNothingPending() {
        when(persistService.findRetryable(anyInt(), anyInt(), anyInt())).thenReturn(List.of());

        RefundRetryRunner.Summary summary = runner(20_000L).runOnce();

        verify(refundService, never()).execute(anyString());
        assertThat(summary.scanned()).isZero();
    }

    @Test
    void retriesEveryPendingRefund() {
        when(persistService.findRetryable(anyInt(), anyInt(), anyInt()))
                .thenReturn(List.of(refund("REF-1"), refund("REF-2"), refund("REF-3")));

        RefundRetryRunner.Summary summary = runner(20_000L).runOnce();

        verify(refundService, times(3)).execute(anyString());
        assertThat(summary.scanned()).isEqualTo(3);
        assertThat(summary.done()).isEqualTo(3);
        assertThat(summary.skipped()).isZero();
    }

    @Test
    void continuesBatchWhenOneRefundFails() {
        when(persistService.findRetryable(anyInt(), anyInt(), anyInt()))
                .thenReturn(List.of(refund("REF-1"), refund("REF-2")));
        doThrow(new IllegalStateException("渠道仍失败")).when(refundService).execute("REF-1");

        RefundRetryRunner.Summary summary = runner(20_000L).runOnce();

        verify(refundService).execute("REF-1");
        verify(refundService).execute("REF-2");
        assertThat(summary.done()).isEqualTo(1);
        assertThat(summary.scanned()).isEqualTo(2);
    }

    /**
     * 没有可重试的单，但悬单还在——这种时候更要把数字报出来，否则"本轮 0 笔"会让人以为一切正常。
     */
    @Test
    void reportsStuckCountWhenNothingPending() {
        when(persistService.findRetryable(anyInt(), anyInt(), anyInt())).thenReturn(List.of());
        when(persistService.countUnsettled()).thenReturn(2L);

        RefundRetryRunner.Summary summary = runner(20_000L).runOnce();

        assertThat(summary.scanned()).isZero();
        assertThat(summary.stuck()).isEqualTo(2L);
    }

    /** 正常跑完一轮也要带上悬单数：跑成功几笔不等于没有需要人管的 */
    @Test
    void reportsStuckCountAfterRound() {
        when(persistService.findRetryable(anyInt(), anyInt(), anyInt())).thenReturn(List.of(refund("REF-1")));
        when(persistService.countUnsettled()).thenReturn(1L);

        RefundRetryRunner.Summary summary = runner(20_000L).runOnce();

        assertThat(summary.done()).isEqualTo(1);
        assertThat(summary.stuck()).isEqualTo(1L);
    }

    @Test
    void passesMinGapToQuery() {
        when(persistService.findRetryable(anyInt(), anyInt(), anyInt())).thenReturn(List.of());

        runner(20_000L).runOnce();

        // 间隔必须一路传到 SQL：传错了排序再对也会一遍遍重试同一批
        verify(persistService)
                .findRetryable(RefundRetryRunner.MAX_ATTEMPTS, RefundRetryRunner.BATCH_SIZE, MIN_GAP_SECONDS);
    }

    @Test
    void stopsWhenBudgetAlreadyExhausted() {
        when(persistService.findRetryable(anyInt(), anyInt(), anyInt()))
                .thenReturn(List.of(refund("REF-1"), refund("REF-2"), refund("REF-3")));

        // 预算为负，等于一进循环就超时：一笔都不该打渠道
        RefundRetryRunner.Summary summary = runner(-1L).runOnce();

        verify(refundService, never()).execute(anyString());
        assertThat(summary.scanned()).isEqualTo(3);
        assertThat(summary.done()).isZero();
        assertThat(summary.skipped()).isEqualTo(3);
    }
}
