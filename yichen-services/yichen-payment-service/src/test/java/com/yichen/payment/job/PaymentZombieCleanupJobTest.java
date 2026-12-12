package com.yichen.payment.job;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.client.OrderInternalClient;
import com.yichen.api.dto.OrderStatusDTO;
import com.yichen.common.core.api.Result;
import com.yichen.payment.dto.ZombieCleanupResult;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.service.PaymentPersistService;
import java.math.BigDecimal;
import java.util.List;
import java.util.stream.LongStream;
import org.junit.jupiter.api.Test;
import org.springframework.test.util.ReflectionTestUtils;

/**
 * 僵尸单清理：订单真关了才清，订单还在等付款的一个字都不能动，"查不到"必须当成"不能清"。
 */
class PaymentZombieCleanupJobTest {

    private final PaymentPersistService persistService = mock(PaymentPersistService.class);
    private final OrderInternalClient orderClient = mock(OrderInternalClient.class);
    private final PaymentZombieCleanupJob job = new PaymentZombieCleanupJob(persistService, orderClient);

    private PaymentEntity payment(long id, String orderNo) {
        PaymentEntity payment = new PaymentEntity();
        payment.setId(id);
        payment.setPaymentNo("PAY" + id);
        payment.setOrderNo(orderNo);
        payment.setAmount(new BigDecimal("399.00"));
        payment.setStatus("WAIT_PAY");
        return payment;
    }

    private List<PaymentEntity> manyPayments(int count) {
        return LongStream.rangeClosed(1, count)
                .mapToObj(id -> payment(id, "OD" + id))
                .toList();
    }

    private Result<OrderStatusDTO> status(String orderNo, String value) {
        return Result.ok(new OrderStatusDTO(orderNo, value));
    }

    @Test
    void closesWhenOrderIsCancelled() {
        when(persistService.findZombieCandidates(anyLong(), eq(0L), anyInt())).thenReturn(List.of(payment(1, "OD1")));
        when(orderClient.statusOf("OD1")).thenReturn(status("OD1", "CANCELLED"));
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(true);

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isEqualTo(1);
        verify(persistService).closeAsZombie(any(), eq("ORDER_CANCELLED"));
    }

    /** 订单表里压根没这条：支付单还挂着 WAIT_PAY 没有任何意义，关掉 */
    @Test
    void closesWhenOrderIsMissing() {
        when(persistService.findZombieCandidates(anyLong(), eq(0L), anyInt())).thenReturn(List.of(payment(1, "OD1")));
        when(orderClient.statusOf("OD1")).thenReturn(status("OD1", OrderStatusDTO.STATUS_MISSING));
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(true);

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isEqualTo(1);
        verify(persistService).closeAsZombie(any(), eq("ORDER_MISSING"));
    }

    /** 订单还在等付款：这是正常在途单，清掉它等于把用户正在付的款作废 */
    @Test
    void neverTouchesOrderStillWaitingForPayment() {
        when(persistService.findZombieCandidates(anyLong(), eq(0L), anyInt())).thenReturn(List.of(payment(1, "OD1")));
        when(orderClient.statusOf("OD1")).thenReturn(status("OD1", "PENDING_PAYMENT"));

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isZero();
        assertThat(result.skipped()).isEqualTo(1);
        verify(persistService, never()).closeAsZombie(any(), anyString());
    }

    /** 订单已支付却还挂着 WAIT_PAY：历史数据有问题，必须人工看，不能顺手关掉 */
    @Test
    void neverTouchesPaidOrder() {
        when(persistService.findZombieCandidates(anyLong(), eq(0L), anyInt())).thenReturn(List.of(payment(1, "OD1")));
        when(orderClient.statusOf("OD1")).thenReturn(status("OD1", "PAID"));

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isZero();
        verify(persistService, never()).closeAsZombie(any(), anyString());
    }

    /** 订单服务不可用：不知道 ≠ 不存在，必须跳过 */
    @Test
    void skipsWhenOrderStatusUnknown() {
        when(persistService.findZombieCandidates(anyLong(), eq(0L), anyInt())).thenReturn(List.of(payment(1, "OD1")));
        when(orderClient.statusOf("OD1")).thenReturn(Result.ok(null));

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isZero();
        assertThat(result.skipped()).isEqualTo(1);
        verify(persistService, never()).closeAsZombie(any(), anyString());
    }

    /** 条件更新 0 行说明这一瞬间用户付了钱，不能算关闭 */
    @Test
    void doesNotCountWhenConditionalUpdateLoses() {
        when(persistService.findZombieCandidates(anyLong(), eq(0L), anyInt())).thenReturn(List.of(payment(1, "OD1")));
        when(orderClient.statusOf("OD1")).thenReturn(status("OD1", "CANCELLED"));
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(false);

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isZero();
        assertThat(result.skipped()).isEqualTo(1);
    }

    /** 订单服务整体挂了：连续查不到就收工，别白打几百次 Feign */
    @Test
    void abortsEarlyWhenOrderServiceKeepsFailing() {
        when(persistService.findZombieCandidates(anyLong(), eq(0L), anyInt())).thenReturn(orders(1, 100));
        when(orderClient.statusOf(anyString())).thenReturn(Result.ok(null));

        ZombieCleanupResult result = job.cleanup(0, 5);

        // 阈值 20：第 20 次就该退出，不会把 100 条全问一遍
        assertThat(result.skipped()).isEqualTo(20);
        verify(orderClient, times(20)).statusOf(anyString());
        verify(persistService, times(1)).findZombieCandidates(anyLong(), anyLong(), anyInt());
    }

    /** 满批必须继续翻页：存量近两千条，每轮只清 100 条要跑十几轮 */
    @Test
    void keepsFetchingNextBatchWhileFull() {
        when(persistService.findZombieCandidates(anyLong(), eq(0L), anyInt())).thenReturn(orders(1, 100));
        when(persistService.findZombieCandidates(anyLong(), eq(100L), anyInt())).thenReturn(orders(101, 30));
        when(orderClient.statusOf(anyString())).thenAnswer(inv -> status(inv.getArgument(0), "CANCELLED"));
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(true);

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.scanned()).isEqualTo(130);
        assertThat(result.closed()).isEqualTo(130);
        verify(persistService).findZombieCandidates(anyLong(), eq(100L), anyInt());
    }

    private List<PaymentEntity> orders(long fromId, int count) {
        return LongStream.range(fromId, fromId + count)
                .mapToObj(id -> payment(id, "OD" + id))
                .toList();
    }

    @Test
    void stopsAtTimeBudgetEvenInsideOneBatch() {
        // 一批 100 条，每条问一次订单要 15ms：预算 60ms 只够问三四条。
        // 预算只在批末检查的话，这一批会跑完 100 条（1.5 秒），等于没有预算。
        ReflectionTestUtils.setField(job, "batchSize", 100);
        ReflectionTestUtils.setField(job, "maxDurationMillis", 60L);
        when(persistService.findZombieCandidates(anyLong(), eq(0L), anyInt())).thenReturn(manyPayments(100));
        when(orderClient.statusOf(anyString())).thenAnswer(invocation -> {
            Thread.sleep(15);
            String orderNo = invocation.getArgument(0);
            return status(orderNo, "MISSING");
        });
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(true);

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.scanned()).isLessThan(100).isPositive();
        verify(persistService, times(result.scanned())).closeAsZombie(any(), eq("ORDER_MISSING"));
    }

    @Test
    void keepsGoingAfterOneCallTimesOut() {
        // 读超时抛出来的是 RuntimeException：这一条算跳过，不能把整轮带崩
        when(persistService.findZombieCandidates(anyLong(), eq(0L), anyInt()))
                .thenReturn(List.of(payment(1, "OD-SLOW"), payment(2, "OD-OK")));
        when(orderClient.statusOf("OD-SLOW")).thenThrow(new IllegalStateException("Read timed out"));
        when(orderClient.statusOf("OD-OK")).thenReturn(status("OD-OK", "CANCELLED"));
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(true);

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isEqualTo(1);
        assertThat(result.skipped()).isEqualTo(1);
        verify(persistService).closeAsZombie(any(), eq("ORDER_CANCELLED"));
    }
}
