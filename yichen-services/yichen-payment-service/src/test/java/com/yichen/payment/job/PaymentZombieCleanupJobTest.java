package com.yichen.payment.job;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.lenient;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.client.OrderInternalClient;
import com.yichen.api.dto.OrderStatusDTO;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.api.Result;
import com.yichen.payment.dto.ZombieCleanupResult;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.service.PaymentPersistService;
import java.math.BigDecimal;
import java.time.LocalDateTime;
import java.util.List;
import java.util.Optional;
import java.util.stream.LongStream;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.test.util.ReflectionTestUtils;

/**
 * 僵尸单清理：订单真关了才清，订单还在等付款的一个字都不能动，"查不到"必须当成"不能清"。
 */
class PaymentZombieCleanupJobTest {

    private final PaymentPersistService persistService = mock(PaymentPersistService.class);
    private final OrderInternalClient orderClient = mock(OrderInternalClient.class);
    private static final LocalDateTime EPOCH = LocalDateTime.of(1970, 1, 1, 0, 0);

    private final RedisCacheHelper cacheHelper = mock(RedisCacheHelper.class);
    private final PaymentZombieCleanupJob job = new PaymentZombieCleanupJob(persistService, orderClient, cacheHelper);

    /**
     * 默认"没有游标"：绝大多数用例都从 id=0 开始扫。放在 {@code @BeforeEach} 而不是字段里，
     * 是为了让用例自己设的游标桩不会被这里的默认桩覆盖（先执行 BeforeEach，再执行用例体）。
     */
    @BeforeEach
    void noCursorByDefault() {
        lenient().when(cacheHelper.get(anyString(), eq(String.class))).thenReturn(Optional.empty());
    }

    /** 造一条候选单。create_time 跟着 id 单调递增，游标是 (create_time, id) 两列，两者要一致 */
    private PaymentEntity payment(long id, String orderNo) {
        PaymentEntity payment = new PaymentEntity();
        payment.setId(id);
        payment.setPaymentNo("PAY" + id);
        payment.setOrderNo(orderNo);
        payment.setAmount(new BigDecimal("399.00"));
        payment.setStatus("WAIT_PAY");
        payment.setCreateTime(EPOCH.plusSeconds(id));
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
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(List.of(payment(1, "OD1")));
        when(orderClient.statusOf("OD1")).thenReturn(status("OD1", "CANCELLED"));
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(true);

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isEqualTo(1);
        verify(persistService).closeAsZombie(any(), eq("ORDER_CANCELLED"));
    }

    /** 订单表里压根没这条：支付单还挂着 WAIT_PAY 没有任何意义，关掉 */
    @Test
    void closesWhenOrderIsMissing() {
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(List.of(payment(1, "OD1")));
        when(orderClient.statusOf("OD1")).thenReturn(status("OD1", OrderStatusDTO.STATUS_MISSING));
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(true);

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isEqualTo(1);
        verify(persistService).closeAsZombie(any(), eq("ORDER_MISSING"));
    }

    /** 订单还在等付款：这是正常在途单，清掉它等于把用户正在付的款作废 */
    @Test
    void neverTouchesOrderStillWaitingForPayment() {
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(List.of(payment(1, "OD1")));
        when(orderClient.statusOf("OD1")).thenReturn(status("OD1", "PENDING_PAYMENT"));

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isZero();
        assertThat(result.skipped()).isEqualTo(1);
        verify(persistService, never()).closeAsZombie(any(), anyString());
    }

    /** 订单已支付却还挂着 WAIT_PAY：历史数据有问题，必须人工看，不能顺手关掉 */
    @Test
    void neverTouchesPaidOrder() {
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(List.of(payment(1, "OD1")));
        when(orderClient.statusOf("OD1")).thenReturn(status("OD1", "PAID"));

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isZero();
        verify(persistService, never()).closeAsZombie(any(), anyString());
    }

    /** 订单服务不可用：不知道 ≠ 不存在，必须跳过 */
    @Test
    void skipsWhenOrderStatusUnknown() {
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(List.of(payment(1, "OD1")));
        when(orderClient.statusOf("OD1")).thenReturn(Result.ok(null));

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isZero();
        assertThat(result.skipped()).isEqualTo(1);
        verify(persistService, never()).closeAsZombie(any(), anyString());
    }

    /** 条件更新 0 行说明这一瞬间用户付了钱，不能算关闭 */
    @Test
    void doesNotCountWhenConditionalUpdateLoses() {
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(List.of(payment(1, "OD1")));
        when(orderClient.statusOf("OD1")).thenReturn(status("OD1", "CANCELLED"));
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(false);

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isZero();
        assertThat(result.skipped()).isEqualTo(1);
    }

    /** 订单服务整体挂了：连续查不到就收工，别白打几百次 Feign */
    @Test
    void abortsEarlyWhenOrderServiceKeepsFailing() {
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(orders(1, 100));
        when(orderClient.statusOf(anyString())).thenReturn(Result.ok(null));

        ZombieCleanupResult result = job.cleanup(0, 5);

        // 阈值 20：第 20 次就该退出，不会把 100 条全问一遍
        assertThat(result.skipped()).isEqualTo(20);
        verify(orderClient, times(20)).statusOf(anyString());
        verify(persistService, times(1)).findZombieCandidates(anyLong(), any(LocalDateTime.class), anyLong(), anyInt());
    }

    /** 满批必须继续翻页：存量近两千条，每轮只清 100 条要跑十几轮 */
    @Test
    void keepsFetchingNextBatchWhileFull() {
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(orders(1, 100));
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(100L), anyInt()))
                .thenReturn(orders(101, 30));
        when(orderClient.statusOf(anyString())).thenAnswer(inv -> status(inv.getArgument(0), "CANCELLED"));
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(true);

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.scanned()).isEqualTo(130);
        assertThat(result.closed()).isEqualTo(130);
        verify(persistService).findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(100L), anyInt());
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
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(manyPayments(100));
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
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(List.of(payment(1, "OD-SLOW"), payment(2, "OD-OK")));
        when(orderClient.statusOf("OD-SLOW")).thenThrow(new IllegalStateException("Read timed out"));
        when(orderClient.statusOf("OD-OK")).thenReturn(status("OD-OK", "CANCELLED"));
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(true);

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.closed()).isEqualTo(1);
        assertThat(result.skipped()).isEqualTo(1);
        verify(persistService).closeAsZombie(any(), eq("ORDER_CANCELLED"));
    }

    /** 上一轮停在 (00:08:20, 500)，这一轮必须从它之后接着扫，不能又从时间起点开始 */
    @Test
    void should_resume_from_saved_cursor() {
        when(cacheHelper.get(eq(PaymentZombieCleanupJob.CURSOR_KEY), eq(String.class)))
                .thenReturn(Optional.of("1970-01-01T00:08:20|500"));
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(500L), anyInt()))
                .thenReturn(List.of(payment(501, "OD501")));
        when(orderClient.statusOf("OD501")).thenReturn(status("OD501", "CANCELLED"));
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(true);

        job.cleanup(0, 5);

        verify(persistService).findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(500L), anyInt());
        verify(persistService, never()).findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt());
    }

    /**
     * 核心用例：整批都是"清不动"的单（订单还在等付款），游标也必须往前推。
     * 卡住不推，下一轮捞到的还是这同一批，排在后面的真僵尸永远轮不到。
     */
    @Test
    void should_advance_cursor_even_when_whole_batch_is_skipped() {
        when(cacheHelper.get(eq(PaymentZombieCleanupJob.CURSOR_KEY), eq(String.class)))
                .thenReturn(Optional.of("1970-01-01T00:00:00|0"));
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(manyPayments(100));
        when(orderClient.statusOf(anyString())).thenAnswer(inv -> status(inv.getArgument(0), "PENDING_PAYMENT"));

        ZombieCleanupResult result = job.cleanup(0, 1);

        assertThat(result.scanned()).isEqualTo(100);
        assertThat(result.skipped()).isEqualTo(100);
        assertThat(result.closed()).isZero();
        verify(cacheHelper)
                .set(PaymentZombieCleanupJob.CURSOR_KEY, "1970-01-01T00:01:40|100", java.time.Duration.ofDays(1));
    }

    /** 满批之后继续翻页，游标跟着走到最后一批的末尾 */
    @Test
    void should_advance_cursor_to_last_row_of_full_batch() {
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(orders(1, 100));
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(100L), anyInt()))
                .thenReturn(orders(101, 100));
        when(orderClient.statusOf(anyString())).thenAnswer(inv -> status(inv.getArgument(0), "CANCELLED"));
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(true);

        job.cleanup(0, 2);

        verify(cacheHelper)
                .set(PaymentZombieCleanupJob.CURSOR_KEY, "1970-01-01T00:01:40|100", java.time.Duration.ofDays(1));
        verify(cacheHelper)
                .set(PaymentZombieCleanupJob.CURSOR_KEY, "1970-01-01T00:03:20|200", java.time.Duration.ofDays(1));
    }

    /** 不满一批说明扫到底了：清掉游标，下一轮从头再来（在途单可能已经超时关单） */
    @Test
    void should_clear_cursor_when_batch_not_full() {
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(orders(1, 30));
        when(orderClient.statusOf(anyString())).thenAnswer(inv -> status(inv.getArgument(0), "CANCELLED"));
        when(persistService.closeAsZombie(any(), anyString())).thenReturn(true);

        job.cleanup(0, 5);

        verify(cacheHelper).delete(PaymentZombieCleanupJob.CURSOR_KEY);
    }

    /** 一条候选都没有也算扫到底，同样要清游标 */
    @Test
    void should_clear_cursor_when_no_candidates() {
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), anyLong(), anyInt()))
                .thenReturn(List.of());

        ZombieCleanupResult result = job.cleanup(0, 5);

        assertThat(result.scanned()).isZero();
        verify(cacheHelper).delete(PaymentZombieCleanupJob.CURSOR_KEY);
    }

    /** Redis 里存了脏值：不能因为游标解析失败就整个任务不跑，按 0 从头扫 */
    @Test
    void should_start_from_zero_when_cursor_is_malformed() {
        when(cacheHelper.get(eq(PaymentZombieCleanupJob.CURSOR_KEY), eq(String.class)))
                .thenReturn(Optional.of("not-a-cursor"));
        when(persistService.findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt()))
                .thenReturn(List.of());

        job.cleanup(0, 5);

        verify(persistService).findZombieCandidates(anyLong(), any(LocalDateTime.class), eq(0L), anyInt());
    }
}
