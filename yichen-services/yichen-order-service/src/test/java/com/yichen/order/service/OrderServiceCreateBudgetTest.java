package com.yichen.order.service;

import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.doNothing;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.client.InventoryClient;
import com.yichen.api.client.PaymentClient;
import com.yichen.api.client.ProductClient;
import com.yichen.api.client.RefundClient;
import com.yichen.api.dto.InventoryDeductResponse;
import com.yichen.api.dto.ProductDTO;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.api.Result;
import com.yichen.common.core.context.LoginUser;
import com.yichen.common.core.context.UserContext;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import com.yichen.order.dto.CreateOrderRequest;
import com.yichen.order.dto.OrderItemRequest;
import com.yichen.order.mapper.OrderMapper;
import com.yichen.order.support.OrderCreateBudget;
import com.yichen.order.support.OrderEventDispatcher;
import java.math.BigDecimal;
import java.util.List;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

/**
 * 预算耗尽时的两个中止点。
 *
 * <p>要守住的语义：**中止必须落在还能收手的地方**。扣库存之前中止 = 什么都不用做；
 * 扣库存之后中止 = 必须把库存还回去，否则用户没下成单、货却被锁住了。
 * 网关超时的老问题是"用户看到失败、系统却成功"，反过来的"系统失败、货被锁"同样不能留。
 */
class OrderServiceCreateBudgetTest {

    private final OrderMapper orderMapper = mock(OrderMapper.class);
    private final OrderPersistService persistService = mock(OrderPersistService.class);
    private final OrderStockReleaseService stockReleaseService = mock(OrderStockReleaseService.class);
    private final ProductClient productClient = mock(ProductClient.class);
    private final InventoryClient inventoryClient = mock(InventoryClient.class);
    private final PaymentClient paymentClient = mock(PaymentClient.class);
    private final RefundClient refundClient = mock(RefundClient.class);
    private final DomainEventPublisher eventPublisher = mock(DomainEventPublisher.class);
    private final RedisCacheHelper cacheHelper = mock(RedisCacheHelper.class);
    private final OrderCreateBudget createBudget = mock(OrderCreateBudget.class);
    private final OrderEventDispatcher eventDispatcher = mock(OrderEventDispatcher.class);
    private final OrderService orderService = new OrderService(
            orderMapper,
            persistService,
            stockReleaseService,
            productClient,
            inventoryClient,
            paymentClient,
            refundClient,
            eventPublisher,
            cacheHelper,
            createBudget,
            eventDispatcher);

    @BeforeEach
    void setUp() {
        UserContext.set(new LoginUser(100L, "demo", List.of("USER")));
        when(createBudget.start()).thenReturn(0L);
        when(cacheHelper.markIfAbsent(any(), any())).thenReturn(true);
        when(productClient.getProduct(1001L))
                .thenReturn(Result.ok(new ProductDTO(1001L, "机械键盘", new BigDecimal("399.00"), "ON_SALE")));
        when(inventoryClient.deduct(any())).thenReturn(Result.ok(new InventoryDeductResponse("OD1", true, "ok")));
    }

    @AfterEach
    void tearDown() {
        UserContext.clear();
    }

    @Test
    void should_abort_before_deduct_when_budget_exhausted() {
        doThrow(new BizException(ErrorCode.SERVICE_UNAVAILABLE, "下单响应已超出预算，本次在「查询商品 1001」前中止"))
                .when(createBudget)
                .check(anyLong(), anyString());

        assertThatThrownBy(() -> orderService.create(request(), "idem-budget-1"))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("超出预算");

        // 还没扣库存，就不该有任何补偿动作
        verify(inventoryClient, never()).deduct(any());
        verify(inventoryClient, never()).rollback(any());
    }

    @Test
    void should_rollback_stock_when_budget_exhausted_before_payment() {
        // 商品查询、扣库存两次检查放行，第三次（创建支付单）之前才发现预算不够
        doNothing()
                .doNothing()
                .doThrow(new BizException(ErrorCode.SERVICE_UNAVAILABLE, "下单响应已超出预算"))
                .when(createBudget)
                .check(anyLong(), anyString());

        assertThatThrownBy(() -> orderService.create(request(), "idem-budget-2"))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("超出预算");

        verify(inventoryClient).deduct(any());
        // 已经扣掉的库存必须还回去，否则就是"单没下成、货被锁"
        verify(inventoryClient).rollback(any());
        verify(paymentClient, never()).create(any());
        verify(eventDispatcher, never()).dispatch(any());
    }

    private CreateOrderRequest request() {
        return new CreateOrderRequest(List.of(new OrderItemRequest(1001L, 1)), "预算测试");
    }
}
