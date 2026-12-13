package com.yichen.payment.service;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.ArgumentMatchers.isNull;
import static org.mockito.Mockito.doAnswer;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.payment.callback.PaymentCallbackAck;
import com.yichen.payment.channel.ChannelQueryGateway;
import com.yichen.payment.channel.ChannelTradeResult;
import com.yichen.payment.entity.PaymentEntity;
import java.math.BigDecimal;
import java.time.LocalDateTime;
import java.util.ArrayList;
import java.util.List;
import java.util.Optional;
import org.junit.jupiter.api.Test;

/**
 * 主动查单：渠道没付就什么都不做；金额不一致宁可不动；单笔异常不影响整批；
 * 渠道变慢时守住单轮时间预算。
 */
class PaymentQueryRunnerTest {

    private static final LocalDateTime LAST_CREATE_TIME = LocalDateTime.of(2026, 12, 12, 10, 0, 0);

    private final PaymentPersistService persistService = mock(PaymentPersistService.class);
    private final PaymentService paymentService = mock(PaymentService.class);
    private final ChannelQueryGateway queryGateway = mock(ChannelQueryGateway.class);

    private PaymentQueryRunner newRunner(long maxDurationMillis) {
        return new PaymentQueryRunner(
                persistService, paymentService, queryGateway, 2L, 30L, 50, 10, maxDurationMillis, "mock");
    }

    private PaymentQueryRunner runner() {
        return newRunner(20_000L);
    }

    private PaymentEntity payment(String paymentNo) {
        PaymentEntity payment = new PaymentEntity();
        payment.setPaymentNo(paymentNo);
        payment.setOrderNo("OD-" + paymentNo);
        payment.setAmount(new BigDecimal("399.00"));
        payment.setStatus("WAIT_PAY");
        return payment;
    }

    private ChannelTradeResult trade(String amount) {
        return new ChannelTradeResult("TRADE-" + amount, new BigDecimal(amount), true);
    }

    private void stubBatch(List<PaymentEntity> batch) {
        when(persistService.findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt()))
                .thenReturn(batch);
    }

    @Test
    void skipsWhenNoStalePayment() {
        stubBatch(List.of());

        runner().runOnce();

        verify(queryGateway, never()).queryPaid(anyString());
    }

    @Test
    void skipsWhenChannelSaysUnpaid() {
        stubBatch(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.empty());

        runner().runOnce();

        verify(paymentService, never()).applyChannelPaid(anyString(), anyString(), anyString(), any());
    }

    @Test
    void appliesWhenChannelPaidAndAmountMatches() {
        stubBatch(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.of(trade("399.00")));
        when(paymentService.applyChannelPaid(eq("mock"), eq("PAY-1"), eq("TRADE-399.00"), any()))
                .thenReturn(new PaymentCallbackAck("PAY-1", "OD-PAY-1", new BigDecimal("399.00"), "PAID", true, false));

        PaymentQueryRunner.Summary summary = runner().runOnce();

        verify(paymentService).applyChannelPaid("mock", "PAY-1", "TRADE-399.00", new BigDecimal("399.00"));
        org.assertj.core.api.Assertions.assertThat(summary.paid()).isEqualTo(1);
        org.assertj.core.api.Assertions.assertThat(summary.truncated()).isFalse();
    }

    @Test
    void refusesWhenAmountDiffers() {
        stubBatch(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.of(trade("0.01")));

        runner().runOnce();

        verify(paymentService, never()).applyChannelPaid(anyString(), anyString(), anyString(), any());
    }

    @Test
    void continuesBatchWhenOnePaymentFails() {
        stubBatch(List.of(payment("PAY-1"), payment("PAY-2")));
        when(queryGateway.queryPaid("PAY-1")).thenThrow(new IllegalStateException("渠道超时"));
        when(queryGateway.queryPaid("PAY-2")).thenReturn(Optional.of(trade("399.00")));
        when(paymentService.applyChannelPaid(anyString(), eq("PAY-2"), anyString(), any()))
                .thenReturn(new PaymentCallbackAck("PAY-2", "OD-PAY-2", new BigDecimal("399.00"), "PAID", true, false));

        runner().runOnce();

        verify(paymentService).applyChannelPaid(anyString(), eq("PAY-2"), anyString(), any());
    }

    @Test
    void doesNotCountDuplicatedAsFix() {
        stubBatch(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.of(trade("399.00")));
        when(paymentService.applyChannelPaid(anyString(), anyString(), anyString(), any()))
                .thenReturn(new PaymentCallbackAck("PAY-1", "OD-PAY-1", new BigDecimal("399.00"), "PAID", true, true));

        PaymentQueryRunner.Summary summary = runner().runOnce();

        verify(paymentService).applyChannelPaid(anyString(), anyString(), anyString(), any());
        verify(persistService, never()).findByOrderNo(anyString());
        org.assertj.core.api.Assertions.assertThat(summary.paid()).isZero();
    }

    @Test
    void swallowsSingleFailureWithoutBreakingBatch() {
        stubBatch(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid("PAY-1")).thenReturn(Optional.of(trade("399.00")));
        doThrow(new IllegalStateException("状态已变"))
                .when(paymentService)
                .applyChannelPaid(anyString(), anyString(), anyString(), any());

        runner().runOnce();

        verify(paymentService).applyChannelPaid(anyString(), anyString(), anyString(), any());
    }

    /** 满批必须继续往下翻，否则积压时窗口内靠后的单永远轮不到 */
    @Test
    void should_page_through_when_batch_full() {
        List<PaymentEntity> full = new ArrayList<>();
        for (int i = 0; i < 50; i++) {
            PaymentEntity p = payment("PAY-" + i);
            p.setId((long) (1000 - i));
            // 游标要和排序键同构：排序是 (create_time desc, id desc)，createTime 为空就不该翻页
            p.setCreateTime(LAST_CREATE_TIME);
            full.add(p);
        }
        when(persistService.findStaleWaiting(anyLong(), anyLong(), isNull(), eq(0L), anyInt()))
                .thenReturn(full);
        when(persistService.findStaleWaiting(anyLong(), anyLong(), eq(LAST_CREATE_TIME), eq(951L), anyInt()))
                .thenReturn(List.of());
        when(queryGateway.queryPaid(anyString())).thenReturn(Optional.empty());

        runner().runOnce();

        // 第二批必须从第一批最后一条的 id 继续（951 = 1000 - 49）
        verify(persistService).findStaleWaiting(anyLong(), anyLong(), eq(LAST_CREATE_TIME), eq(951L), anyInt());
    }

    /** 满批但末行没有 create_time：不能翻页，否则游标永远是同一个位置，死循环 */
    @Test
    void should_not_page_when_last_row_lacks_create_time() {
        List<PaymentEntity> full = new ArrayList<>();
        for (int i = 0; i < 50; i++) {
            PaymentEntity p = payment("PAY-" + i);
            p.setId((long) (1000 - i));
            full.add(p); // 故意不设 createTime
        }
        stubBatch(full);
        when(queryGateway.queryPaid(anyString())).thenReturn(Optional.empty());

        runner().runOnce();

        verify(persistService, times(1)).findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt());
    }

    /** 不满一批说明扫到底了，不该再发一次空查询 */
    @Test
    void should_stop_when_batch_not_full() {
        stubBatch(List.of(payment("PAY-1")));
        when(queryGateway.queryPaid(anyString())).thenReturn(Optional.empty());

        runner().runOnce();

        verify(persistService, times(1)).findStaleWaiting(anyLong(), anyLong(), any(), anyLong(), anyInt());
    }

    /**
     * 预算在第一条之前就用尽：一条都不查，但必须说明"被掐断了"。
     *
     * <p>这是配置错了的信号（比如 max-duration-millis 配成 0），不能偷偷跑一条把问题盖住。
     * 负的预算等价于"一进来就超时"。
     */
    @Test
    void should_truncate_before_any_item_when_budget_already_spent() {
        stubBatch(List.of(payment("PAY-1"), payment("PAY-2")));

        PaymentQueryRunner.Summary summary = newRunner(-1L).runOnce();

        verify(queryGateway, never()).queryPaid(anyString());
        org.assertj.core.api.Assertions.assertThat(summary.scanned()).isZero();
        org.assertj.core.api.Assertions.assertThat(summary.truncated()).isTrue();
    }

    /**
     * 渠道慢：预算必须在每一条之前检查。
     *
     * <p>改之前是在一批之后检查——一批 50 条、每条按渠道读超时 2 秒算就是 100 秒，
     * 20 秒的预算等于没有。这里用一次 1.2 秒的慢查询 + 1 秒预算把边界卡出来：
     * 第一条放行（进去时还没超），处理完就已经超了，第二条必须被拦下。
     */
    @Test
    void should_truncate_mid_batch_when_channel_is_slow() {
        stubBatch(List.of(payment("PAY-1"), payment("PAY-2"), payment("PAY-3")));
        doAnswer(invocation -> {
                    Thread.sleep(1200);
                    return Optional.empty();
                })
                .when(queryGateway)
                .queryPaid(anyString());

        PaymentQueryRunner.Summary summary = newRunner(1000L).runOnce();

        org.assertj.core.api.Assertions.assertThat(summary.scanned())
                .as("只处理了第一条，后面的被预算拦下")
                .isEqualTo(1);
        org.assertj.core.api.Assertions.assertThat(summary.truncated()).isTrue();
        verify(queryGateway, times(1)).queryPaid(anyString());
    }
}
