package com.yichen.order.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyList;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.client.InventoryClient;
import com.yichen.api.client.PaymentClient;
import com.yichen.api.client.ProductClient;
import com.yichen.api.client.RefundClient;
import com.yichen.api.dto.InventoryDeductRequest;
import com.yichen.api.dto.InventoryDeductResponse;
import com.yichen.api.dto.PaymentCreateResponse;
import com.yichen.api.dto.ProductDTO;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.api.Result;
import com.yichen.common.core.context.LoginUser;
import com.yichen.common.core.context.UserContext;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import com.yichen.order.dto.CreateOrderRequest;
import com.yichen.order.dto.OrderItemRequest;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.mapper.OrderMapper;
import com.yichen.order.support.OrderCreateBudget;
import com.yichen.order.support.OrderEventDispatcher;
import java.math.BigDecimal;
import java.time.LocalDateTime;
import java.util.List;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;

/**
 * 一单里同一商品出现多行：金额按所有行累加，库存却按 productId 只扣一行——
 * 不合并就会"用户付 3 件的钱、只锁 1 件的货"。这里钉住合并行为。
 */
class OrderServiceMergeItemsTest {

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
        when(productClient.getProduct(1001L))
                .thenReturn(Result.ok(new ProductDTO(1001L, "机械键盘", new BigDecimal("399.00"), "ON_SALE")));
        when(cacheHelper.markIfAbsent(any(), any())).thenReturn(true);
        when(inventoryClient.deduct(any()))
                .thenReturn(Result.ok(new InventoryDeductResponse("OD-MERGE", true, "扣减成功")));
        when(persistService.save(any(), any(), any(), any(), anyList())).thenReturn(savedOrder());
        when(paymentClient.create(any())).thenReturn(Result.ok(new PaymentCreateResponse("PAY1", null, "WAIT_PAY")));
    }

    @AfterEach
    void tearDown() {
        UserContext.clear();
    }

    @Test
    void should_merge_same_product_and_charge_all_quantities() {
        var response =
                orderService.create(request(new OrderItemRequest(1001L, 1), new OrderItemRequest(1001L, 2)), "merge-1");

        // 金额按 3 件算
        assertThat(response.totalAmount()).isEqualByComparingTo("1197.00");
        // 明细合并成一行，商品总数 3
        assertThat(response.items()).hasSize(1);
        assertThat(response.items().get(0).quantity()).isEqualTo(3);

        // 发给库存的请求也只有一条，数量 3——这才是"扣得对"
        ArgumentCaptor<InventoryDeductRequest> captor = ArgumentCaptor.forClass(InventoryDeductRequest.class);
        verify(inventoryClient).deduct(captor.capture());
        assertThat(captor.getValue().items()).hasSize(1);
        assertThat(captor.getValue().items().get(0).quantity()).isEqualTo(3);
    }

    @Test
    void should_reject_when_merged_quantity_exceeds_limit() {
        // 两行 999 绕过单行 @Max(999)，合并后必须拦住
        assertThatThrownBy(() -> orderService.create(
                        request(new OrderItemRequest(1001L, 999), new OrderItemRequest(1001L, 999)), "merge-2"))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("999");

        verify(inventoryClient, never()).deduct(any());
        verify(persistService, never()).save(any(), any(), any(), any(), anyList());
    }

    @Test
    void should_keep_distinct_products_separate() {
        when(productClient.getProduct(1002L))
                .thenReturn(Result.ok(new ProductDTO(1002L, "4K 显示器", new BigDecimal("1899.00"), "ON_SALE")));

        var response =
                orderService.create(request(new OrderItemRequest(1001L, 1), new OrderItemRequest(1002L, 1)), "merge-3");

        assertThat(response.items()).hasSize(2);
        assertThat(response.totalAmount()).isEqualByComparingTo("2298.00");
    }

    /**
     * 入参校验必须发生在加幂等锁之前。
     *
     * <p>反过来写（先 markIfAbsent 加锁、校验放在 try 外面）时，校验抛异常不会有任何代码去释放锁，
     * 这个 key 就被占到 TTL 结束（10 分钟）。用户改对参数后拿同一个 key 重试，一直收到"重复提交"。
     * 正常路径完全看不出来，只有"先发错请求、再用同一个 key 发对的"才会暴露。
     */
    @Test
    void should_not_take_idempotent_lock_when_item_validation_fails() {
        assertThatThrownBy(() -> orderService.create(
                        request(new OrderItemRequest(1001L, 600), new OrderItemRequest(1001L, 600)), "dup-key"))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("999");

        verify(cacheHelper, never()).markIfAbsent(any(), any());
    }

    private CreateOrderRequest request(OrderItemRequest... items) {
        return new CreateOrderRequest(List.of(items), null);
    }

    private OrderEntity savedOrder() {
        OrderEntity order = new OrderEntity();
        order.setOrderNo("OD-MERGE");
        order.setUserId(100L);
        order.setStatus("PENDING_PAYMENT");
        order.setTotalAmount(BigDecimal.ZERO);
        order.setCreateTime(LocalDateTime.now());
        return order;
    }
}
