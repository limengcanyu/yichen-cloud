package com.yichen.order.job;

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

import com.yichen.api.client.PaymentClient;
import com.yichen.api.dto.PaymentCloseResult;
import com.yichen.common.core.api.Result;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.service.OrderPersistService;
import com.yichen.order.service.OrderStockReleaseService;
import java.math.BigDecimal;
import java.time.Duration;
import java.time.LocalDateTime;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.mock.env.MockEnvironment;

/**
 * 超时关单：付了钱的不能关；真没付的才关单并回补库存；支付状态查不到时宁可不关。
 */
class OrderTimeoutCloseJobTest {

    private final OrderPersistService persistService = mock(OrderPersistService.class);
    private final PaymentClient paymentClient = mock(PaymentClient.class);
    private final OrderStockReleaseService stockReleaseService = mock(OrderStockReleaseService.class);
    private final MockEnvironment environment =
            new MockEnvironment().withProperty("yichen.order.timeout-minutes", "15");
    private final OrderTimeoutCloseJob job =
            new OrderTimeoutCloseJob(persistService, paymentClient, stockReleaseService, environment);

    @Test
    void should_mark_paid_instead_of_closing_when_already_paid() {
        when(persistService.findTimeoutUnpaid(any(), anyLong(), anyInt())).thenReturn(List.of(order("OD1", "PAY1")));
        when(paymentClient.closeByOrderNo("OD1"))
                .thenReturn(Result.ok(new PaymentCloseResult("PAY1", "OD1", BigDecimal.TEN, "PAID", false)));
        when(persistService.markPaid("OD1", "PAY1")).thenReturn(true);

        job.closeTimeoutOrders();

        verify(persistService).markPaid("OD1", "PAY1");
        verify(persistService, never()).markCancelled(anyString());
        verify(stockReleaseService, never()).release(anyString());
    }

    @Test
    void should_close_and_release_stock_when_still_waiting_payment() {
        when(persistService.findTimeoutUnpaid(any(), anyLong(), anyInt())).thenReturn(List.of(order("OD2", "PAY2")));
        when(paymentClient.closeByOrderNo("OD2"))
                .thenReturn(Result.ok(new PaymentCloseResult("PAY2", "OD2", BigDecimal.TEN, "CLOSED", true)));
        when(persistService.markCancelled("OD2")).thenReturn(true);

        job.closeTimeoutOrders();

        verify(persistService).markCancelled("OD2");
        verify(stockReleaseService).release("OD2");
    }

    @Test
    void should_skip_when_payment_status_unknown_for_order_with_payment_no() {
        when(persistService.findTimeoutUnpaid(any(), anyLong(), anyInt())).thenReturn(List.of(order("OD3", "PAY3")));
        when(paymentClient.closeByOrderNo("OD3")).thenReturn(Result.ok(null));

        job.closeTimeoutOrders();

        verify(persistService, never()).markCancelled(anyString());
        verify(stockReleaseService, never()).release(anyString());
    }

    /** 支付单没关掉（并发改动、状态还是 WAIT_PAY）：订单不能关，否则又造出一条僵尸支付单 */
    @Test
    void should_skip_when_payment_close_did_not_take_effect() {
        when(persistService.findTimeoutUnpaid(any(), anyLong(), anyInt())).thenReturn(List.of(order("OD7", "PAY7")));
        when(paymentClient.closeByOrderNo("OD7"))
                .thenReturn(Result.ok(new PaymentCloseResult("PAY7", "OD7", BigDecimal.TEN, "WAIT_PAY", false)));

        job.closeTimeoutOrders();

        verify(persistService, never()).markCancelled(anyString());
        verify(stockReleaseService, never()).release(anyString());
    }

    /** 关闭调用本身炸了（下游 503）：跳过这一单，下一轮再来，不能凭"查不到"就关单 */
    @Test
    void should_skip_when_payment_close_call_fails() {
        when(persistService.findTimeoutUnpaid(any(), anyLong(), anyInt())).thenReturn(List.of(order("OD8", "PAY8")));
        when(paymentClient.closeByOrderNo("OD8")).thenThrow(new IllegalStateException("payment 503"));

        job.closeTimeoutOrders();

        verify(persistService, never()).markCancelled(anyString());
        verify(stockReleaseService, never()).release(anyString());
    }

    @Test
    void should_close_when_no_payment_order_was_ever_created() {
        when(persistService.findTimeoutUnpaid(any(), anyLong(), anyInt())).thenReturn(List.of(order("OD4", null)));
        when(persistService.markCancelled("OD4")).thenReturn(true);

        job.closeTimeoutOrders();

        verify(persistService).markCancelled("OD4");
        verify(stockReleaseService).release("OD4");
    }

    @Test
    void should_count_attempt_when_release_fails() {
        when(persistService.findTimeoutUnpaid(any(), anyLong(), anyInt())).thenReturn(List.of(order("OD5", null)));
        when(persistService.markCancelled("OD5")).thenReturn(true);
        when(stockReleaseService.release("OD5")).thenThrow(new IllegalStateException("inventory down"));

        job.closeTimeoutOrders();

        // 回补失败不影响关单，异常被本单兜住，下一轮补偿任务再补
        verify(persistService).markCancelled("OD5");
        verify(stockReleaseService).release("OD5");
    }

    @Test
    void should_release_stock_for_cancelled_orders_in_retry_round() {
        when(persistService.findStockReleasePending(anyInt(), anyInt())).thenReturn(List.of(order("OD6", "PAY6")));

        job.retryStockRelease();

        verify(stockReleaseService).release("OD6");
    }

    /** 一轮回补里成功和失败要分开计数：失败了下次还要试，不能和成功混在一起 */
    @Test
    void should_count_released_and_failed_separately_in_retry_round() {
        when(persistService.findStockReleasePending(5, 10))
                .thenReturn(List.of(order("ODA", null), order("ODB", null), order("ODC", null)));
        when(stockReleaseService.release("ODA")).thenReturn(true);
        when(stockReleaseService.release("ODB")).thenReturn(false);
        when(stockReleaseService.release("ODC")).thenThrow(new IllegalStateException("inventory down"));
        when(persistService.findStockReleaseStuck(5, 10)).thenReturn(List.of(order("ODZ", null)));

        var result = job.retryStockRelease(5, 10);

        assertThat(result.scanned()).isEqualTo(3);
        assertThat(result.released()).isEqualTo(1);
        // 抛异常和"返回 false"都算失败：一个单炸了不能把整批算成成功
        assertThat(result.failed()).isEqualTo(2);
        assertThat(result.stuck()).isEqualTo(1);
    }

    /**
     * 待到顶的单一单都不剩、可重试的也没有，但历史毒单还在——这种时候更要报出来。
     * 旧实现只数"捞到几单"，毒单永远不进任何输出，库存少了没人知道。
     */
    @Test
    void should_report_stuck_even_when_nothing_retryable() {
        when(persistService.findStockReleasePending(5, 10)).thenReturn(List.of());
        when(persistService.findStockReleaseStuck(5, 10)).thenReturn(List.of(order("ODX", null), order("ODY", null)));

        var result = job.retryStockRelease(5, 10);

        assertThat(result.scanned()).isZero();
        assertThat(result.released()).isZero();
        assertThat(result.failed()).isZero();
        assertThat(result.stuck()).isEqualTo(2);
    }

    /**
     * 积压 80 单：满批 50 单必须继续捞第二批。旧实现每轮只处理 50 单，
     * 200 单积压要 4 轮、4 分钟才清完，库存跟着延后释放。
     */
    @Test
    void should_keep_fetching_next_batch_while_full() {
        when(persistService.findTimeoutUnpaid(any(), eq(0L), anyInt())).thenReturn(orders(1, 50));
        when(persistService.findTimeoutUnpaid(any(), eq(50L), anyInt())).thenReturn(orders(51, 30));
        when(persistService.markCancelled(anyString())).thenReturn(true);

        job.closeTimeoutOrders();

        // 游标是上一批最后一个 id，不是 0 也不是 offset
        verify(persistService).findTimeoutUnpaid(any(), eq(50L), anyInt());
        verify(persistService, times(80)).markCancelled(anyString());
    }

    /** 批没满说明后面没有了，不能再发一次空查——积压清空后每轮都多打一次库是无谓的 */
    @Test
    void should_stop_when_batch_is_partial() {
        when(persistService.findTimeoutUnpaid(any(), anyLong(), anyInt())).thenReturn(orders(1, 30));
        when(persistService.markCancelled(anyString())).thenReturn(true);

        job.closeTimeoutOrders();

        verify(persistService, times(1)).findTimeoutUnpaid(any(), anyLong(), anyInt());
        verify(persistService, times(30)).markCancelled(anyString());
    }

    private List<OrderEntity> orders(long fromId, int count) {
        return java.util.stream.LongStream.range(fromId, fromId + count)
                .mapToObj(id -> {
                    OrderEntity o = order("OD" + id, null);
                    o.setId(id);
                    return o;
                })
                .toList();
    }

    private OrderEntity order(String orderNo, String paymentNo) {
        OrderEntity order = new OrderEntity();
        order.setOrderNo(orderNo);
        order.setPaymentNo(paymentNo);
        order.setStatus("PENDING_PAYMENT");
        return order;
    }

    /**
     * 热刷新的核心断言：Nacos 改完配置后 Environment 里是新值，下一轮 job 必须用新值。
     * 旧实现把阈值锁在构造器参数里，改了配置要重启才生效——这正是这轮修的东西。
     */
    @Test
    void should_use_new_timeout_on_next_run_after_config_change() {
        when(persistService.findTimeoutUnpaid(any(), anyLong(), anyInt())).thenReturn(List.of());

        environment.setProperty("yichen.order.timeout-minutes", "30");
        job.closeTimeoutOrders();
        LocalDateTime deadlineWith30 = captureDeadline();

        environment.setProperty("yichen.order.timeout-minutes", "2");
        job.closeTimeoutOrders();
        LocalDateTime deadlineWith2 = captureDeadline();

        assertThat(Duration.between(deadlineWith30, LocalDateTime.now()))
                .isBetween(Duration.ofMinutes(29), Duration.ofMinutes(31));
        assertThat(Duration.between(deadlineWith2, LocalDateTime.now()))
                .isBetween(Duration.ofMinutes(1), Duration.ofMinutes(3));
    }

    @Test
    void should_fallback_to_default_when_timeout_missing() {
        when(persistService.findTimeoutUnpaid(any(), anyLong(), anyInt())).thenReturn(List.of());
        MockEnvironment empty = new MockEnvironment();
        new OrderTimeoutCloseJob(persistService, paymentClient, stockReleaseService, empty).closeTimeoutOrders();

        assertThat(Duration.between(captureDeadline(), LocalDateTime.now()))
                .isBetween(Duration.ofMinutes(14), Duration.ofMinutes(16));
    }

    /** 阈值配成 0 或负数会让所有待支付单下一轮被立刻关掉，等于关掉支付入口，必须按配错处理 */
    @Test
    void should_fallback_to_default_when_timeout_not_positive() {
        when(persistService.findTimeoutUnpaid(any(), anyLong(), anyInt())).thenReturn(List.of());
        environment.setProperty("yichen.order.timeout-minutes", "0");
        job.closeTimeoutOrders();

        assertThat(Duration.between(captureDeadline(), LocalDateTime.now()))
                .isBetween(Duration.ofMinutes(14), Duration.ofMinutes(16));
    }

    private LocalDateTime captureDeadline() {
        ArgumentCaptor<LocalDateTime> captor = ArgumentCaptor.forClass(LocalDateTime.class);
        verify(persistService, org.mockito.Mockito.atLeastOnce())
                .findTimeoutUnpaid(captor.capture(), anyLong(), anyInt());
        return captor.getValue();
    }
}
