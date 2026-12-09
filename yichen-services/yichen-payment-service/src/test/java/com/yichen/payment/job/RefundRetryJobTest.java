package com.yichen.payment.job;

import com.yichen.payment.entity.RefundEntity;
import com.yichen.payment.service.RefundPersistService;
import com.yichen.payment.service.RefundService;
import org.junit.jupiter.api.Test;

import java.math.BigDecimal;
import java.util.List;

import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

/**
 * 退款重试任务：没单子就不调用；单笔失败不能拖垮整批。
 */
class RefundRetryJobTest {

    private final RefundPersistService persistService = mock(RefundPersistService.class);
    private final RefundService refundService = mock(RefundService.class);
    private final RefundRetryJob job = new RefundRetryJob(persistService, refundService);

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
        when(persistService.findRetryable(anyInt(), anyInt())).thenReturn(List.of());

        job.retryPendingRefunds();

        verify(refundService, never()).execute(anyString());
    }

    @Test
    void continuesBatchWhenOneRefundFails() {
        when(persistService.findRetryable(anyInt(), anyInt()))
                .thenReturn(List.of(refund("REF-1"), refund("REF-2")));
        doThrow(new IllegalStateException("渠道仍失败")).when(refundService).execute("REF-1");

        job.retryPendingRefunds();

        verify(refundService).execute("REF-1");
        verify(refundService).execute("REF-2");
    }

    @Test
    void retriesEveryPendingRefund() {
        when(persistService.findRetryable(anyInt(), anyInt()))
                .thenReturn(List.of(refund("REF-1"), refund("REF-2"), refund("REF-3")));

        job.retryPendingRefunds();

        verify(refundService, times(3)).execute(anyString());
    }
}
