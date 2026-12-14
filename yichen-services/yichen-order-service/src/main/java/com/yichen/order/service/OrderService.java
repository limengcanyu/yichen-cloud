package com.yichen.order.service;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.baomidou.mybatisplus.extension.plugins.pagination.Page;
import com.yichen.api.client.InventoryClient;
import com.yichen.api.client.PaymentClient;
import com.yichen.api.client.ProductClient;
import com.yichen.api.client.RefundClient;
import com.yichen.api.dto.InventoryDeductRequest;
import com.yichen.api.dto.InventoryItemRequest;
import com.yichen.api.dto.OrderStatusDTO;
import com.yichen.api.dto.PaymentCreateRequest;
import com.yichen.api.dto.PaymentCreateResponse;
import com.yichen.api.dto.ProductDTO;
import com.yichen.api.dto.RefundInfoDTO;
import com.yichen.api.event.OrderCreatedPayload;
import com.yichen.api.event.OrderItemPayload;
import com.yichen.common.cache.CacheKeys;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.api.PageQuery;
import com.yichen.common.core.api.PageResult;
import com.yichen.common.core.api.Result;
import com.yichen.common.core.context.UserContext;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.data.support.PageConverter;
import com.yichen.common.mq.event.EventEnvelope;
import com.yichen.common.mq.event.KafkaTopics;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import com.yichen.order.dto.CreateOrderRequest;
import com.yichen.order.dto.OrderItemRequest;
import com.yichen.order.dto.OrderItemResponse;
import com.yichen.order.dto.OrderResponse;
import com.yichen.order.dto.StockReleaseStuckItem;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.entity.OrderItemEntity;
import com.yichen.order.mapper.OrderMapper;
import com.yichen.order.support.OrderCreateBudget;
import com.yichen.order.support.OrderEventDispatcher;
import com.yichen.order.support.OrderNoGenerator;
import java.math.BigDecimal;
import java.time.Duration;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Service;

/**
 * 下单编排。一致性问题用"扣库存 -> 落单 -> 建支付单"的正向流程 + 失败补偿（回滚库存）解决，
 * 不引入 Seata 这类强依赖；对账/定时补偿任务可作为二期增强。
 */
@Service
public class OrderService {

    private static final Logger log = LoggerFactory.getLogger(OrderService.class);
    private static final Duration IDEMPOTENT_TTL = Duration.ofMinutes(10);
    private static final String STATUS_PENDING_PAYMENT = "PENDING_PAYMENT";
    private static final String STATUS_PAID = "PAID";
    private static final String STATUS_CANCELLED = "CANCELLED";
    private static final String SETTLEMENT_UNPAID = "UNPAID";
    private static final String SETTLEMENT_PAID = "PAID";
    private static final String SETTLEMENT_CLOSED = "CLOSED";
    private static final String SETTLEMENT_REFUNDED = "REFUNDED";
    private static final String SETTLEMENT_PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED";
    private static final int MAX_ITEM_QUANTITY = 999;

    private final OrderMapper orderMapper;
    private final OrderPersistService persistService;
    private final OrderStockReleaseService stockReleaseService;
    private final ProductClient productClient;
    private final InventoryClient inventoryClient;
    private final PaymentClient paymentClient;
    private final RefundClient refundClient;
    private final DomainEventPublisher eventPublisher;
    private final RedisCacheHelper cacheHelper;
    private final OrderCreateBudget createBudget;
    private final OrderEventDispatcher eventDispatcher;

    public OrderService(
            OrderMapper orderMapper,
            OrderPersistService persistService,
            OrderStockReleaseService stockReleaseService,
            ProductClient productClient,
            InventoryClient inventoryClient,
            PaymentClient paymentClient,
            RefundClient refundClient,
            DomainEventPublisher eventPublisher,
            RedisCacheHelper cacheHelper,
            OrderCreateBudget createBudget,
            OrderEventDispatcher eventDispatcher) {
        this.orderMapper = orderMapper;
        this.persistService = persistService;
        this.stockReleaseService = stockReleaseService;
        this.productClient = productClient;
        this.inventoryClient = inventoryClient;
        this.paymentClient = paymentClient;
        this.refundClient = refundClient;
        this.eventPublisher = eventPublisher;
        this.cacheHelper = cacheHelper;
        this.createBudget = createBudget;
        this.eventDispatcher = eventDispatcher;
    }

    public OrderResponse create(CreateOrderRequest request, String idempotencyKey) {
        Long userId = UserContext.requireUserId();
        // 先做入参校验再加幂等锁：mergeItems 抛异常时锁还没加，不会把 key 占住。
        // 反过来写（先加锁、校验在 try 外）会让一次参数错误把这个 key 锁满整个 TTL，
        // 用户拿同一个 key 重试一直收到"重复提交"，10 分钟内下不了单。
        List<OrderItemRequest> mergedItems = mergeItems(request.items());
        boolean idempotentLocked = acquireIdempotentLock(idempotencyKey);
        try {
            // 预算从锁之后起算：等锁的时间不该算进"我还能不能在网关超时前答完"
            long deadline = createBudget.start();
            String orderNo = OrderNoGenerator.next();

            List<OrderItemEntity> items = new ArrayList<>(mergedItems.size());
            List<InventoryItemRequest> inventoryItems = new ArrayList<>(mergedItems.size());
            BigDecimal totalAmount = BigDecimal.ZERO;

            for (OrderItemRequest itemRequest : mergedItems) {
                createBudget.check(deadline, "查询商品 " + itemRequest.productId());
                ProductDTO product =
                        unwrap(productClient.getProduct(itemRequest.productId()), ErrorCode.PRODUCT_NOT_FOUND);
                if (product == null) {
                    throw new BizException(ErrorCode.PRODUCT_NOT_FOUND);
                }
                if (!product.onSale()) {
                    throw new BizException(ErrorCode.PRODUCT_OFF_SALE, "商品 " + product.name() + " 已下架");
                }
                OrderItemEntity item = new OrderItemEntity();
                item.setOrderNo(orderNo);
                item.setProductId(product.id());
                item.setProductName(product.name());
                item.setPrice(product.price());
                item.setQuantity(itemRequest.quantity());
                items.add(item);

                totalAmount = totalAmount.add(product.price().multiply(BigDecimal.valueOf(itemRequest.quantity())));
                inventoryItems.add(new InventoryItemRequest(product.id(), itemRequest.quantity()));
            }

            InventoryDeductRequest deductRequest = new InventoryDeductRequest(orderNo, inventoryItems);
            createBudget.check(deadline, "扣减库存");
            unwrap(inventoryClient.deduct(deductRequest), ErrorCode.INVENTORY_NOT_ENOUGH);

            try {
                OrderEntity order = persistService.save(orderNo, userId, totalAmount, request.remark(), items);

                createBudget.check(deadline, "创建支付单");
                PaymentCreateResponse payment = unwrap(
                        paymentClient.create(new PaymentCreateRequest(orderNo, totalAmount, userId)),
                        ErrorCode.SERVICE_UNAVAILABLE);
                persistService.attachPayment(orderNo, payment.paymentNo());

                publishOrderCreated(orderNo, userId, totalAmount, items);
                log.info("下单成功 orderNo={} userId={} amount={}", orderNo, userId, totalAmount);
                return new OrderResponse(
                        orderNo,
                        STATUS_PENDING_PAYMENT,
                        SETTLEMENT_UNPAID,
                        totalAmount,
                        payment.paymentNo(),
                        order.getCreateTime(),
                        toItemResponses(items),
                        null);
            } catch (RuntimeException ex) {
                // 库存已扣但后续步骤失败：立即回滚库存，避免"少卖"。
                // 回滚本身也要兜住异常，否则下游再抖一下会把真正的失败原因盖掉
                log.warn("下单后续步骤失败，触发库存回滚 orderNo={}", orderNo, ex);
                try {
                    inventoryClient.rollback(deductRequest);
                } catch (RuntimeException rollbackEx) {
                    log.error("库存回滚失败，需要补偿任务介入 orderNo={} items={}", orderNo, inventoryItems, rollbackEx);
                }
                throw ex;
            }
        } catch (RuntimeException ex) {
            releaseIdempotentLock(idempotencyKey, idempotentLocked);
            throw ex;
        }
    }

    /**
     * 用户主动取消待支付订单。
     *
     * <p>只能取消自己的单；已支付的单不允许取消（要走退款），重复取消是幂等的、直接返回当前状态。
     * 关单用条件更新兜住并发：如果这一瞬间支付事件先落地，更新 0 行，按"已支付"处理，绝不回补库存。
     * 回补库存失败不影响取消结果——订单已是 {@code CANCELLED}，补偿任务会按 {@code stock_released=0} 继续补。
     */
    public OrderResponse cancel(String orderNo) {
        OrderEntity order = persistService.requireByOrderNo(orderNo);
        Long userId = UserContext.requireUserId();
        if (!order.getUserId().equals(userId) && !UserContext.require().isAdmin()) {
            throw new BizException(ErrorCode.FORBIDDEN, "无权取消他人订单");
        }
        if (STATUS_CANCELLED.equals(order.getStatus())) {
            return toResponse(order, persistService.itemsOf(orderNo));
        }
        if (STATUS_PAID.equals(order.getStatus()) || !persistService.markCancelled(orderNo)) {
            throw new BizException(ErrorCode.ORDER_STATUS_INVALID, "订单已支付，不能取消");
        }
        closePaymentQuietly(orderNo);
        stockReleaseService.release(orderNo);
        log.info("用户取消订单 orderNo={} userId={}", orderNo, userId);
        return toResponse(persistService.requireByOrderNo(orderNo), persistService.itemsOf(orderNo));
    }

    /**
     * 取消订单后顺手把支付单关掉，别留下"订单已取消、支付单还 WAIT_PAY"的僵尸单
     * （库里曾积压 1779 条，把主动查单的队列头部占死）。
     *
     * <p>这里和超时关单任务顺序相反：那边是<b>先关支付单、再关订单</b>，因为批量任务可以重试；
     * 这边是用户点取消，不能因为支付服务抖一下就取消不了，所以取消了再 best-effort 关单。
     * 万一没关掉，支付单还落在主动查单的 30 分钟窗口里，用户真付了钱会被退款兜底。
     */
    private void closePaymentQuietly(String orderNo) {
        try {
            paymentClient.closeByOrderNo(orderNo);
        } catch (RuntimeException ex) {
            log.error("取消订单后关闭支付单失败 orderNo={}", orderNo, ex);
        }
    }

    /** 内部对账用：只关心订单在不在，不加权限判断（调用方是服务，不是用户） */
    public boolean exists(String orderNo) {
        return persistService.existsByOrderNo(orderNo);
    }

    /**
     * 内部用：订单当前状态，给支付服务清理僵尸单。
     *
     * <p>订单不存在时返回 {@code status=MISSING} 而不是 null——null 留给了"查询失败"，
     * 让调用方能分清"这单真的没了"（可以清理）和"我现在不知道"（必须跳过）。
     */
    public OrderStatusDTO statusOf(String orderNo) {
        OrderEntity order = persistService.findByOrderNo(orderNo);
        if (order == null) {
            return new OrderStatusDTO(orderNo, OrderStatusDTO.STATUS_MISSING);
        }
        return new OrderStatusDTO(orderNo, order.getStatus());
    }

    public OrderResponse detail(String orderNo) {
        OrderEntity order = persistService.requireByOrderNo(orderNo);
        Long currentUserId = UserContext.requireUserId();
        if (!order.getUserId().equals(currentUserId) && !UserContext.require().isAdmin()) {
            throw new BizException(ErrorCode.FORBIDDEN, "无权查看他人订单");
        }
        return toResponse(order, persistService.itemsOf(orderNo));
    }

    public PageResult<OrderResponse> myOrders(PageQuery query) {
        Long userId = UserContext.requireUserId();
        Page<OrderEntity> page = orderMapper.selectPage(
                new Page<>(query.pageNum(), query.pageSize()),
                new LambdaQueryWrapper<OrderEntity>()
                        .eq(OrderEntity::getUserId, userId)
                        .orderByDesc(OrderEntity::getId));
        // 列表刻意不查退款：每单一次远程调用会让"我的订单"随页大小线性变慢，
        // 需要看退款进度的场景是用户点开某一单，走详情接口。
        // 明细也一次批量捞回来——逐单查的话一页 25 单就是 25 条 SQL，页大小越大越糟。
        Map<String, List<OrderItemEntity>> itemsByOrder = persistService.itemsByOrderNos(
                page.getRecords().stream().map(OrderEntity::getOrderNo).toList());
        return PageConverter.toPageResult(
                page, order -> toResponse(order, itemsByOrder.getOrDefault(order.getOrderNo(), List.of()), null));
    }

    /**
     * 人工把回补次数到顶的订单重新打开，交给定时任务再补一次。
     *
     * <p>为什么需要：{@code retryStockRelease} 只捞 {@code release_attempts < 5} 的单，
     * 到顶之后自动任务永远不碰它，清单能看但没有"再试一次"的入口——和退款 FAILED 是同一类缺口。
     * 重开只把 attempts 归零，状态和明细都不动；真回补成功与否由下一轮任务决定。
     */
    public void reopenStockRelease(String orderNo) {
        OrderEntity order = persistService.requireByOrderNo(orderNo);
        if (!STATUS_CANCELLED.equals(order.getStatus())) {
            throw new BizException(ErrorCode.ORDER_STATUS_INVALID, "只有已取消的订单需要回补库存，当前=" + order.getStatus());
        }
        if (Integer.valueOf(1).equals(order.getStockReleased())) {
            throw new BizException(ErrorCode.ORDER_STATUS_INVALID, "该订单库存已回补，不需要重开");
        }
        if (!persistService.reopenStockRelease(orderNo)) {
            throw new BizException(ErrorCode.ORDER_STATUS_INVALID, "订单状态已被并发修改，请刷新后重试");
        }
        log.info("库存回补重新打开 orderNo={} 原 attempts={} 原状态={}", orderNo, order.getReleaseAttempts(), order.getStatus());
    }

    /** 库存回补重试到顶的单，给人工排查用 */
    public List<StockReleaseStuckItem> listStockReleaseStuck(int maxAttempts, int limit) {
        return persistService.findStockReleaseStuck(maxAttempts, limit).stream()
                .map(order -> new StockReleaseStuckItem(
                        order.getOrderNo(), order.getReleaseAttempts(), order.getTotalAmount(), order.getCreateTime()))
                .toList();
    }

    private void publishOrderCreated(String orderNo, Long userId, BigDecimal totalAmount, List<OrderItemEntity> items) {
        List<OrderItemPayload> payloads = items.stream()
                .map(item -> new OrderItemPayload(
                        item.getProductId(), item.getProductName(), item.getQuantity(), item.getPrice()))
                .toList();
        OrderCreatedPayload payload = new OrderCreatedPayload(orderNo, userId, totalAmount, payloads);
        EventEnvelope envelope = EventEnvelope.of("ORDER_CREATED", orderNo, payload);
        // 必须异步：KafkaTemplate.send 在拿不到元数据时会按 max.block.ms 阻塞调用线程，
        // 调大这个值原本是为了"别丢消息"，结果会把下单请求拖过网关超时（详见 OrderEventDispatcher）
        eventDispatcher.dispatch(() -> eventPublisher.publish(KafkaTopics.ORDER_CREATED, envelope));
    }

    /**
     * 同一商品在一单里出现多行时必须合并数量。库存侧以 {@code (order_no, product_id, type)} 唯一索引做幂等闸门，
     * 拆成多行只会扣掉第一行，而金额按所有行累加——用户付 3 件的钱、只锁 1 件的货，是实打实的超卖。
     * 合并后仍受单商品 999 件上限约束，否则两行 999 会绕过参数校验。
     */
    private List<OrderItemRequest> mergeItems(List<OrderItemRequest> items) {
        Map<Long, Integer> merged = new LinkedHashMap<>();
        for (OrderItemRequest item : items) {
            merged.merge(item.productId(), item.quantity(), Integer::sum);
        }
        List<OrderItemRequest> result = new ArrayList<>(merged.size());
        merged.forEach((productId, quantity) -> {
            if (quantity > MAX_ITEM_QUANTITY) {
                throw new BizException(ErrorCode.BAD_REQUEST, "单个商品最多购买 " + MAX_ITEM_QUANTITY + " 件");
            }
            result.add(new OrderItemRequest(productId, quantity));
        });
        return result;
    }

    private boolean acquireIdempotentLock(String idempotencyKey) {
        if (idempotencyKey == null || idempotencyKey.isBlank()) {
            return false;
        }
        boolean locked = cacheHelper.markIfAbsent(CacheKeys.orderIdempotent(idempotencyKey), IDEMPOTENT_TTL);
        if (!locked) {
            throw new BizException(ErrorCode.ORDER_DUPLICATE_SUBMIT);
        }
        return true;
    }

    private void releaseIdempotentLock(String idempotencyKey, boolean locked) {
        if (locked && idempotencyKey != null) {
            cacheHelper.delete(CacheKeys.orderIdempotent(idempotencyKey));
        }
    }

    private <T> T unwrap(Result<T> result, ErrorCode fallback) {
        if (result == null) {
            throw new BizException(fallback);
        }
        if (!result.isSuccess()) {
            throw new BizException(result.code(), result.message());
        }
        if (result.data() == null) {
            throw new BizException(fallback);
        }
        return result.data();
    }

    private OrderResponse toResponse(OrderEntity order, List<OrderItemEntity> items) {
        return toResponse(order, items, refundOf(order));
    }

    private OrderResponse toResponse(OrderEntity order, List<OrderItemEntity> items, RefundInfoDTO refund) {
        return new OrderResponse(
                order.getOrderNo(),
                order.getStatus(),
                settlementStatusOf(order, refund),
                order.getTotalAmount(),
                order.getPaymentNo(),
                order.getCreateTime(),
                items.stream()
                        .map(item -> new OrderItemResponse(
                                item.getProductId(), item.getProductName(), item.getPrice(), item.getQuantity()))
                        .toList(),
                refund);
    }

    /**
     * 结算视角的状态。订单表里没有"已退款"，全额退款后 {@code status} 仍是 {@code PAID}——
     * 钱已经退了、订单还显示已支付，用户会以为没退。这里把退款信息合进去，给前端一个能直接展示的值。
     *
     * <p>只认 {@code REFUNDED}：退款单还在 REQUIRED/REFUNDING 说明钱没出去，不能提前说"已退款"；
     * FAILED 已经转人工，同样不能。金额等于订单金额算全额，否则算部分退款。
     */
    private String settlementStatusOf(OrderEntity order, RefundInfoDTO refund) {
        if (refund != null && SETTLEMENT_REFUNDED.equals(refund.status())) {
            boolean full = refund.amount() != null && refund.amount().compareTo(order.getTotalAmount()) >= 0;
            return full ? SETTLEMENT_REFUNDED : SETTLEMENT_PARTIALLY_REFUNDED;
        }
        return switch (order.getStatus()) {
            case STATUS_PENDING_PAYMENT -> SETTLEMENT_UNPAID;
            case STATUS_PAID -> SETTLEMENT_PAID;
            case STATUS_CANCELLED -> SETTLEMENT_CLOSED;
            default -> order.getStatus();
        };
    }

    /**
     * 只有"曾经付过钱"的订单才可能有退款：待支付的单必然没有，其余状态都问一次。
     * 已关闭订单对应"关单后支付成功"的自动退款，已支付订单对应客服/售后退款。
     * 退款查询是纯展示信息，失败一律降级成 null——订单详情不能因为支付服务抖动而打不开。
     */
    private RefundInfoDTO refundOf(OrderEntity order) {
        if (STATUS_PENDING_PAYMENT.equals(order.getStatus())) {
            return null;
        }
        try {
            Result<RefundInfoDTO> result = refundClient.getByOrderNo(order.getOrderNo());
            return result == null ? null : result.data();
        } catch (RuntimeException ex) {
            log.warn("订单详情查询退款信息失败，降级为不展示 orderNo={}", order.getOrderNo(), ex);
            return null;
        }
    }

    private List<OrderItemResponse> toItemResponses(List<OrderItemEntity> items) {
        return items.stream()
                .map(item -> new OrderItemResponse(
                        item.getProductId(), item.getProductName(), item.getPrice(), item.getQuantity()))
                .toList();
    }
}
