package com.yichen.payment.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.dto.RefundCreateRequest;
import com.yichen.api.dto.RefundInfoDTO;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.entity.RefundEntity;
import java.math.BigDecimal;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.dao.DuplicateKeyException;

/**
 * 退款：只能退已支付的支付单、订单号必须与支付单匹配、失败累加次数到上限转人工、已退款幂等。
 */
class RefundServiceTest {

    private final RefundPersistService persistService = mock(RefundPersistService.class);
    private final PaymentPersistService paymentPersistService = mock(PaymentPersistService.class);
    private final RefundGateway gateway = mock(RefundGateway.class);
    // 200ms 超时足够短，测超时分支不用等 5 秒；也远小于 60 秒租约
    private final RefundService refundService = new RefundService(persistService, paymentPersistService, gateway, 200L);

    @BeforeEach
    void grantLeaseByDefault() {
        when(persistService.tryAcquireExecution(anyString())).thenReturn(true);
    }

    private RefundCreateRequest request() {
        return new RefundCreateRequest("ORD-1", "PAY-1", new BigDecimal("399.00"), "订单已关闭");
    }

    private PaymentEntity payment(String status, String orderNo) {
        PaymentEntity payment = new PaymentEntity();
        payment.setPaymentNo("PAY-1");
        payment.setOrderNo(orderNo);
        payment.setAmount(new BigDecimal("399.00"));
        payment.setStatus(status);
        return payment;
    }

    private RefundEntity refund(String status, int attempts) {
        RefundEntity refund = new RefundEntity();
        refund.setRefundNo("REF-1");
        refund.setOrderNo("ORD-1");
        refund.setPaymentNo("PAY-1");
        refund.setAmount(new BigDecimal("399.00"));
        refund.setStatus(status);
        refund.setAttempts(attempts);
        return refund;
    }

    @Test
    void createRejectsUnpaidPayment() {
        when(paymentPersistService.requireByPaymentNo("PAY-1")).thenReturn(payment("WAIT_PAY", "ORD-1"));

        assertThatThrownBy(() -> refundService.create(request()))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.REFUND_STATUS_INVALID.getCode());
        verify(persistService, never()).createOrReuse(any());
    }

    @Test
    void createRejectsOrderMismatch() {
        when(paymentPersistService.requireByPaymentNo("PAY-1")).thenReturn(payment("PAID", "ORD-OTHER"));

        assertThatThrownBy(() -> refundService.create(request()))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("订单号与支付单不匹配");
        verify(persistService, never()).createOrReuse(any());
    }

    @Test
    void createBuildsPendingRefund() {
        when(paymentPersistService.requireByPaymentNo("PAY-1")).thenReturn(payment("PAID", "ORD-1"));
        when(persistService.createOrReuse(any())).thenAnswer(invocation -> invocation.getArgument(0));

        RefundInfoDTO dto = refundService.create(request());

        assertThat(dto.status()).isEqualTo("REQUIRED");
        assertThat(dto.orderNo()).isEqualTo("ORD-1");
        assertThat(dto.attempts()).isZero();
        assertThat(dto.refundNo()).startsWith("REF");
    }

    @Test
    void createRejectsAmountOverPayment() {
        when(paymentPersistService.requireByPaymentNo("PAY-1")).thenReturn(payment("PAID", "ORD-1"));

        assertThatThrownBy(() ->
                        refundService.create(new RefundCreateRequest("ORD-1", "PAY-1", new BigDecimal("499.00"), "超退")))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("超过支付金额");
        verify(persistService, never()).createOrReuse(any());
    }

    @Test
    void createAllowsPartialRefundBelowPaymentAmount() {
        when(paymentPersistService.requireByPaymentNo("PAY-1")).thenReturn(payment("PAID", "ORD-1"));
        when(persistService.createOrReuse(any())).thenAnswer(invocation -> invocation.getArgument(0));

        RefundInfoDTO dto =
                refundService.create(new RefundCreateRequest("ORD-1", "PAY-1", new BigDecimal("0.01"), "部分退款"));

        assertThat(dto.amount()).isEqualByComparingTo("0.01");
    }

    @Test
    void createReusesExistingRefundAfterUniqueKeyConflict() {
        when(paymentPersistService.requireByPaymentNo("PAY-1")).thenReturn(payment("PAID", "ORD-1"));
        RefundEntity existing = refund("REQUIRED", 0);
        existing.setRefundNo("REF-EXISTING");
        when(persistService.createOrReuse(any()))
                .thenThrow(new DuplicateKeyException("uk_order_no"))
                .thenReturn(existing);

        RefundInfoDTO dto = refundService.create(request());

        assertThat(dto.refundNo()).isEqualTo("REF-EXISTING");
    }

    @Test
    void executeSkipsChannelWhenLeaseNotAcquired() {
        when(persistService.requireByRefundNo("REF-1")).thenReturn(refund("REFUNDING", 1));
        when(persistService.tryAcquireExecution("REF-1")).thenReturn(false);

        RefundInfoDTO dto = refundService.execute("REF-1");

        // 别的线程正在退这张单，这里一次渠道都不能调，否则就是重复打款
        verify(gateway, never()).refund(anyString(), anyString(), any());
        assertThat(dto.refundNo()).isEqualTo("REF-1");
    }

    @Test
    void executeMarksRefunded() {
        when(persistService.requireByRefundNo("REF-1"))
                .thenReturn(refund("REQUIRED", 0))
                .thenReturn(refund("REFUNDED", 0));

        RefundInfoDTO dto = refundService.execute("REF-1");

        verify(gateway).refund(eq("REF-1"), eq("PAY-1"), any());
        verify(persistService).markRefunded(eq("REF-1"), any());
        assertThat(dto.status()).isEqualTo("REFUNDED");
    }

    @Test
    void executeIsIdempotentWhenAlreadyRefunded() {
        when(persistService.requireByRefundNo("REF-1")).thenReturn(refund("REFUNDED", 1));

        RefundInfoDTO dto = refundService.execute("REF-1");

        assertThat(dto.status()).isEqualTo("REFUNDED");
        verify(gateway, never()).refund(anyString(), anyString(), any());
    }

    @Test
    void executeRecordsFailureAndKeepsRetrying() {
        when(persistService.requireByRefundNo("REF-1")).thenReturn(refund("REQUIRED", 0));
        doThrow(new IllegalStateException("渠道超时")).when(gateway).refund(anyString(), anyString(), any());

        assertThatThrownBy(() -> refundService.execute("REF-1"))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.REFUND_FAILED.getCode());
        verify(persistService).recordFailure(eq("REF-1"), eq(1), eq("REFUNDING"), anyString());
        verify(persistService, never()).markRefunded(anyString(), any());
    }

    @Test
    void executeGivesUpAfterThreeFailures() {
        when(persistService.requireByRefundNo("REF-1")).thenReturn(refund("REFUNDING", 2));
        doThrow(new IllegalStateException("渠道超时")).when(gateway).refund(anyString(), anyString(), any());

        assertThatThrownBy(() -> refundService.execute("REF-1"))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("转人工");
        verify(persistService).recordFailure(eq("REF-1"), eq(3), eq("FAILED"), anyString());
    }

    @Test
    void executeRefusesFailedRefund() {
        when(persistService.requireByRefundNo("REF-1")).thenReturn(refund("FAILED", 3));

        assertThatThrownBy(() -> refundService.execute("REF-1"))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.REFUND_STATUS_INVALID.getCode());
        verify(gateway, never()).refund(anyString(), anyString(), any());
    }

    @Test
    void executeMarksUnknownWhenChannelTimesOut() throws Exception {
        when(persistService.requireByRefundNo("REF-1")).thenReturn(refund("REQUIRED", 0));
        // 渠道卡住 2 秒，远超 200ms 超时
        org.mockito.Mockito.doAnswer(invocation -> {
                    Thread.sleep(2000);
                    return null;
                })
                .when(gateway)
                .refund(anyString(), anyString(), any());

        assertThatThrownBy(() -> refundService.execute("REF-1"))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("结果未知");
        // 关键：不是 recordFailure（那会被自动重试），而是 markUnknown（退出队列等人工）
        verify(persistService).markUnknown(eq("REF-1"), eq(1), anyString());
        verify(persistService, never())
                .recordFailure(anyString(), org.mockito.ArgumentMatchers.anyInt(), anyString(), any());
        verify(persistService, never()).markRefunded(anyString(), any());
    }

    @Test
    void executeRefusesUnknownRefund() {
        when(persistService.requireByRefundNo("REF-1")).thenReturn(refund("UNKNOWN", 1));

        assertThatThrownBy(() -> refundService.execute("REF-1"))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("结果未知");
        // 结果未知的单绝不能再打渠道：可能已经退成功
        verify(gateway, never()).refund(anyString(), anyString(), any());
    }

    /** FAILED 是死单：重开之后回到 REQUIRED、attempts 归零，自动重试才会再捞它 */
    @Test
    void reopenPutsFailedRefundBackToRequired() {
        RefundEntity failed = refund("FAILED", 3);
        RefundEntity reopened = refund("REQUIRED", 0);
        when(persistService.requireByRefundNo("REF-1")).thenReturn(failed, reopened);
        when(persistService.reopenFailed("REF-1")).thenReturn(true);

        RefundInfoDTO dto = refundService.reopen("REF-1");

        verify(persistService).reopenFailed("REF-1");
        assertThat(dto.status()).isEqualTo("REQUIRED");
        assertThat(dto.attempts()).isZero();
    }

    /** 只认 FAILED：REFUNDED 重开等于重复退款，UNKNOWN 得先定性，正在重试的更不该动 */
    @Test
    void reopenRefusesNonFailedRefund() {
        when(persistService.requireByRefundNo("REF-1")).thenReturn(refund("REFUNDED", 1));

        assertThatThrownBy(() -> refundService.reopen("REF-1"))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("只有失败转人工");

        verify(persistService, never()).reopenFailed(anyString());
    }

    /** 条件更新失败（并发下别人先改了状态）：不能假装成功，否则运维以为已经排进重试了 */
    @Test
    void reopenFailsWhenStateChangedConcurrently() {
        when(persistService.requireByRefundNo("REF-1")).thenReturn(refund("FAILED", 3));
        when(persistService.reopenFailed("REF-1")).thenReturn(false);

        assertThatThrownBy(() -> refundService.reopen("REF-1"))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("并发修改");
    }

    @Test
    void resolveUnknownOnlyAcceptsFinalStatus() {
        assertThatThrownBy(() -> refundService.resolveUnknown("REF-1", "REFUNDING", null))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("REFUNDED 或 FAILED");

        when(persistService.resolveUnknown(eq("REF-1"), eq("REFUNDING"), any())).thenReturn(false);
        assertThatThrownBy(() -> refundService.resolveUnknown("REF-1", "REFUNDED", null))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("不在结果未知状态");
    }

    @Test
    void rejectsChannelTimeoutNotShorterThanLease() {
        assertThatThrownBy(() -> new RefundService(persistService, paymentPersistService, gateway, 60_000L))
                .isInstanceOf(IllegalStateException.class)
                .hasMessageContaining("重复退款");
    }
}
