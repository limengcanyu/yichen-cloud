package com.yichen.payment.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.ArgumentMatchers.isNull;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.payment.entity.RefundEntity;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import java.math.BigDecimal;
import java.util.ArrayList;
import java.util.List;
import java.util.Optional;
import org.junit.jupiter.api.Test;

/**
 * 退款自动查单：只认"确定答案"，其余一律不动；单笔异常不影响整批；预算到了就停。
 *
 * <p>五条分支对应 design 文档 §2 的表：成功落 REFUNDED、失败落 FAILED、查不到不动、
 * 金额不一致不动、查单抛异常不动。
 */
class RefundQueryRunnerTest {

    private final RefundPersistService persistService = mock(RefundPersistService.class);
    private final RefundQueryGateway queryGateway = mock(RefundQueryGateway.class);
    private final SimpleMeterRegistry registry = new SimpleMeterRegistry();

    private RefundQueryRunner runner(long maxDurationMillis) {
        return new RefundQueryRunner(persistService, queryGateway, registry, 5L, 50, 4, maxDurationMillis);
    }

    private RefundQueryRunner runner() {
        return runner(20_000L);
    }

    private RefundEntity refund(String refundNo, String amount) {
        RefundEntity refund = new RefundEntity();
        refund.setRefundNo(refundNo);
        refund.setOrderNo("OD-" + refundNo);
        refund.setPaymentNo("PAY-" + refundNo);
        refund.setAmount(new BigDecimal(amount));
        refund.setStatus("UNKNOWN");
        refund.setAttempts(1);
        return refund;
    }

    private void givenUnknowns(RefundEntity... refunds) {
        when(persistService.findUnknownOlderThan(anyLong(), anyInt())).thenReturn(new ArrayList<>(List.of(refunds)));
    }

    private double result(String tag) {
        return registry.get("yichen_payment_refund_query_total")
                .tag("result", tag)
                .counter()
                .count();
    }

    @Test
    void should_settle_refunded_when_channel_confirms_success_and_amount_matches() {
        givenUnknowns(refund("REF1", "399.00"));
        when(queryGateway.queryRefund("REF1"))
                .thenReturn(Optional.of(new RefundTrade("T1", new BigDecimal("399.00"), true)));
        when(persistService.resolveUnknown(eq("REF1"), eq("REFUNDED"), any(), anyString()))
                .thenReturn(true);

        RefundQueryRunner.Summary summary = runner().runOnce();

        assertThat(summary.scanned()).isEqualTo(1);
        assertThat(summary.refunded()).isEqualTo(1);
        // 落 REFUNDED 必须带退款时间，否则报表里的"已退金额"查不到时间维度
        verify(persistService).resolveUnknown(eq("REF1"), eq("REFUNDED"), any(), anyString());
        assertThat(result("refunded")).isEqualTo(1d);
    }

    @Test
    void should_settle_failed_when_channel_confirms_failure() {
        givenUnknowns(refund("REF2", "399.00"));
        when(queryGateway.queryRefund("REF2"))
                .thenReturn(Optional.of(new RefundTrade("T2", new BigDecimal("399.00"), false)));
        when(persistService.resolveUnknown(eq("REF2"), eq("FAILED"), isNull(), anyString()))
                .thenReturn(true);

        RefundQueryRunner.Summary summary = runner().runOnce();

        assertThat(summary.failed()).isEqualTo(1);
        // 落 FAILED 不能写退款时间：钱没退出去，写了等于伪造事实
        verify(persistService).resolveUnknown(eq("REF2"), eq("FAILED"), isNull(), anyString());
    }

    @Test
    void should_leave_unknown_when_channel_has_no_such_refund() {
        givenUnknowns(refund("REF3", "399.00"));
        when(queryGateway.queryRefund("REF3")).thenReturn(Optional.empty());

        RefundQueryRunner.Summary summary = runner().runOnce();

        assertThat(summary.notFound()).isEqualTo(1);
        assertThat(summary.refunded()).isZero();
        // 查不到 ≠ 没退成。凭这个改状态就是重复退款的开端
        verify(persistService, never()).resolveUnknown(anyString(), anyString(), any(), anyString());
    }

    @Test
    void should_leave_unknown_when_channel_amount_mismatches() {
        givenUnknowns(refund("REF4", "399.00"));
        when(queryGateway.queryRefund("REF4"))
                .thenReturn(Optional.of(new RefundTrade("T4", new BigDecimal("9.99"), true)));

        RefundQueryRunner.Summary summary = runner().runOnce();

        assertThat(summary.scanned()).isEqualTo(1);
        assertThat(summary.refunded()).isZero();
        verify(persistService, never()).resolveUnknown(anyString(), anyString(), any(), anyString());
        assertThat(result("amount_mismatch")).isEqualTo(1d);
    }

    @Test
    void should_isolate_single_failure_and_keep_processing_rest_of_batch() {
        givenUnknowns(refund("REF5", "1.00"), refund("REF6", "1.00"));
        when(queryGateway.queryRefund("REF5")).thenThrow(new IllegalStateException("渠道 502"));
        when(queryGateway.queryRefund("REF6"))
                .thenReturn(Optional.of(new RefundTrade("T6", new BigDecimal("1.00"), true)));
        when(persistService.resolveUnknown(eq("REF6"), eq("REFUNDED"), any(), anyString()))
                .thenReturn(true);

        RefundQueryRunner.Summary summary = runner().runOnce();

        assertThat(summary.errors()).isEqualTo(1);
        assertThat(summary.refunded()).isEqualTo(1);
        assertThat(result("error")).isEqualTo(1d);
    }

    @Test
    void should_count_skipped_when_row_was_settled_concurrently() {
        givenUnknowns(refund("REF7", "1.00"));
        when(queryGateway.queryRefund("REF7"))
                .thenReturn(Optional.of(new RefundTrade("T7", new BigDecimal("1.00"), true)));
        // 条件更新改到 0 行：人工刚好在这一瞬间 resolve 了
        when(persistService.resolveUnknown(eq("REF7"), eq("REFUNDED"), any(), anyString()))
                .thenReturn(false);

        RefundQueryRunner.Summary summary = runner().runOnce();

        assertThat(summary.refunded()).isZero();
        assertThat(result("skipped")).isEqualTo(1d);
    }

    @Test
    void should_stop_at_time_budget() {
        RefundEntity first = refund("REF8", "1.00");
        RefundEntity second = refund("REF9", "1.00");
        givenUnknowns(first, second);
        when(queryGateway.queryRefund(anyString())).thenReturn(Optional.empty());

        // 预算 0 毫秒：第一条之前就超了
        RefundQueryRunner.Summary summary = runner(0L).runOnce();

        assertThat(summary.scanned()).isZero();
        assertThat(summary.truncated()).isEqualTo(1);
        verify(queryGateway, never()).queryRefund(anyString());
    }
}
