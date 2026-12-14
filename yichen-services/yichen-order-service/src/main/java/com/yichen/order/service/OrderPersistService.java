package com.yichen.order.service;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.baomidou.mybatisplus.core.conditions.update.LambdaUpdateWrapper;
import com.yichen.api.event.OrderCreatedPayload;
import com.yichen.api.event.OrderItemPayload;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.mq.codec.EventEnvelopeCodec;
import com.yichen.common.mq.event.EventEnvelope;
import com.yichen.common.mq.event.KafkaTopics;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.entity.OrderItemEntity;
import com.yichen.order.mapper.OrderItemMapper;
import com.yichen.order.mapper.OrderMapper;
import java.math.BigDecimal;
import java.time.LocalDateTime;
import java.util.ArrayList;
import java.util.Collection;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/**
 * 订单持久化。刻意与编排逻辑分离：这里只有短事务，
 * 远程调用（库存、支付）永远不放在事务里，避免长事务把连接池拖死。
 */
@Service
public class OrderPersistService {

    private static final String STATUS_PENDING_PAYMENT = "PENDING_PAYMENT";
    private static final String STATUS_PAID = "PAID";
    private static final String STATUS_CANCELLED = "CANCELLED";

    private final OrderMapper orderMapper;
    private final OrderItemMapper orderItemMapper;
    private final OrderEventOutboxService outboxService;
    private final EventEnvelopeCodec codec;

    public OrderPersistService(
            OrderMapper orderMapper,
            OrderItemMapper orderItemMapper,
            OrderEventOutboxService outboxService,
            EventEnvelopeCodec codec) {
        this.orderMapper = orderMapper;
        this.orderItemMapper = orderItemMapper;
        this.outboxService = outboxService;
        this.codec = codec;
    }

    @Transactional(rollbackFor = Exception.class)
    public OrderEntity save(
            String orderNo, Long userId, BigDecimal totalAmount, String remark, List<OrderItemEntity> items) {
        OrderEntity order = new OrderEntity();
        order.setOrderNo(orderNo);
        order.setUserId(userId);
        order.setTotalAmount(totalAmount);
        order.setStatus(STATUS_PENDING_PAYMENT);
        order.setStockReleased(0);
        order.setReleaseAttempts(0);
        order.setRemark(remark);
        orderMapper.insert(order);
        items.forEach(orderItemMapper::insert);
        // 事件与订单同一个事务：提交了单就一定发得出去（可能晚几秒，由 OrderEventRelayJob 补）
        enqueueOrderCreated(order, items);
        return order;
    }

    /**
     * 把 {@code ORDER_CREATED} 事件写进本地消息表。信封在**写库这一刻**就定稿（eventId 固定），
     * 之后无论重试多少次，消费端看到的都是同一个 eventId，幂等才有依据。
     */
    private void enqueueOrderCreated(OrderEntity order, List<OrderItemEntity> items) {
        List<OrderItemPayload> payloads = items.stream()
                .map(item -> new OrderItemPayload(
                        item.getProductId(), item.getProductName(), item.getQuantity(), item.getPrice()))
                .toList();
        EventEnvelope envelope = EventEnvelope.of(
                "ORDER_CREATED",
                order.getOrderNo(),
                new OrderCreatedPayload(order.getOrderNo(), order.getUserId(), order.getTotalAmount(), payloads));
        outboxService.enqueue(
                envelope.eventId(), KafkaTopics.ORDER_CREATED, order.getOrderNo(), codec.encode(envelope));
    }

    @Transactional(rollbackFor = Exception.class)
    public void attachPayment(String orderNo, String paymentNo) {
        OrderEntity order = requireByOrderNo(orderNo);
        order.setPaymentNo(paymentNo);
        orderMapper.updateById(order);
    }

    /**
     * 支付成功回调，幂等：条件更新只对"待支付"生效，重复事件或并发消费都不会写坏状态。
     * 返回 true 表示本次真正完成了状态推进。
     */
    @Transactional(rollbackFor = Exception.class)
    public boolean markPaid(String orderNo, String paymentNo) {
        int rows = orderMapper.update(
                null,
                new LambdaUpdateWrapper<OrderEntity>()
                        .eq(OrderEntity::getOrderNo, orderNo)
                        .eq(OrderEntity::getStatus, "PENDING_PAYMENT")
                        .set(OrderEntity::getStatus, "PAID")
                        .set(OrderEntity::getPaymentNo, paymentNo));
        if (rows > 0) {
            return true;
        }
        // 没更新到：要么订单不存在，要么已经是终态，需要区分开给调用方看
        OrderEntity order =
                orderMapper.selectOne(new LambdaQueryWrapper<OrderEntity>().eq(OrderEntity::getOrderNo, orderNo));
        if (order == null) {
            throw new BizException(ErrorCode.ORDER_NOT_FOUND);
        }
        if (STATUS_PAID.equals(order.getStatus())) {
            return false;
        }
        throw new BizException(ErrorCode.ORDER_STATUS_INVALID);
    }

    /**
     * 关闭订单（超时关单、用户主动取消共用）：只有仍在"待支付"的订单会被关，
     * 返回 false 说明这一单已经被别的线程推进过（支付成功或已关闭），
     * 调用方不要再回补库存，避免把已支付的订单库存补回去。
     */
    @Transactional(rollbackFor = Exception.class)
    public boolean markCancelled(String orderNo) {
        int rows = orderMapper.update(
                null,
                new LambdaUpdateWrapper<OrderEntity>()
                        .eq(OrderEntity::getOrderNo, orderNo)
                        .eq(OrderEntity::getStatus, STATUS_PENDING_PAYMENT)
                        .set(OrderEntity::getStatus, STATUS_CANCELLED)
                        .set(OrderEntity::getStockReleased, 0)
                        .set(OrderEntity::getReleaseAttempts, 0));
        return rows > 0;
    }

    /** 标记库存已回补。回补接口本身幂等，这里只是让补偿任务不再捞它 */
    @Transactional(rollbackFor = Exception.class)
    public void markStockReleased(String orderNo) {
        orderMapper.update(
                null,
                new LambdaUpdateWrapper<OrderEntity>()
                        .eq(OrderEntity::getOrderNo, orderNo)
                        .eq(OrderEntity::getStatus, STATUS_CANCELLED)
                        .set(OrderEntity::getStockReleased, 1));
    }

    /**
     * 人工重开：把回补次数归零，让 {@code retryStockRelease} 重新把它当"待回补"捞。
     *
     * <p>条件里带 {@code status='CANCELLED' AND stock_released=0}：已经补上的单不能被重开，
     * 否则下一轮会再回补一次——库存服务靠 {@code (order_no, product_id, type)} 唯一键兜住重复，
     * 但"补上了又被打回待补"这种状态本身就是错的，不该让它出现。
     */
    public boolean reopenStockRelease(String orderNo) {
        return orderMapper.update(
                        null,
                        new LambdaUpdateWrapper<OrderEntity>()
                                .eq(OrderEntity::getOrderNo, orderNo)
                                .eq(OrderEntity::getStatus, STATUS_CANCELLED)
                                .eq(OrderEntity::getStockReleased, 0)
                                .set(OrderEntity::getReleaseAttempts, 0))
                > 0;
    }

    /** 回补失败累加次数，超过阈值后不再自动重试，留给人工 */
    @Transactional(rollbackFor = Exception.class)
    public void increaseReleaseAttempts(String orderNo) {
        OrderEntity order =
                orderMapper.selectOne(new LambdaQueryWrapper<OrderEntity>().eq(OrderEntity::getOrderNo, orderNo));
        int attempts = order == null || order.getReleaseAttempts() == null ? 0 : order.getReleaseAttempts();
        orderMapper.update(
                null,
                new LambdaUpdateWrapper<OrderEntity>()
                        .eq(OrderEntity::getOrderNo, orderNo)
                        .set(OrderEntity::getReleaseAttempts, attempts + 1));
    }

    /** 订单号是否存在。对账用，走唯一索引，不用把整行查出来 */
    public boolean existsByOrderNo(String orderNo) {
        return orderMapper.exists(new LambdaQueryWrapper<OrderEntity>().eq(OrderEntity::getOrderNo, orderNo));
    }

    /** 待关单的超时订单：仍待支付且建单时间早于截止时间 */
    public List<OrderEntity> findTimeoutUnpaid(LocalDateTime deadline, long cursor, int limit) {
        return orderMapper.selectList(new LambdaQueryWrapper<OrderEntity>()
                .eq(OrderEntity::getStatus, STATUS_PENDING_PAYMENT)
                .lt(OrderEntity::getCreateTime, deadline)
                // 按 id 游标翻页：一轮里不重复捞同一批，也不会因为 offset 深分页而变慢
                .gt(OrderEntity::getId, cursor)
                .orderByAsc(OrderEntity::getId)
                .last("limit " + limit));
    }

    /** 已关单但库存没补上的订单，失败次数控制在阈值内，避免毒单一直占着队列头部 */
    public List<OrderEntity> findStockReleasePending(int maxAttempts, int limit) {
        return orderMapper.selectList(new LambdaQueryWrapper<OrderEntity>()
                .eq(OrderEntity::getStatus, STATUS_CANCELLED)
                .eq(OrderEntity::getStockReleased, 0)
                .lt(OrderEntity::getReleaseAttempts, maxAttempts)
                .orderByAsc(OrderEntity::getId)
                .last("limit " + limit));
    }

    /**
     * 回补失败次数到顶的单：{@code retryStockRelease} 不再捞它们，只能人工处理。
     *
     * <p>走 {@code idx_release_pending (status, stock_released, id)}：两个等值条件定位，
     * 按 id 有序取前 N 条。这条路径和"待回补"用的是同一个索引，只是 attempts 的比较方向相反。
     */
    public List<OrderEntity> findStockReleaseStuck(int maxAttempts, int limit) {
        return orderMapper.selectList(new LambdaQueryWrapper<OrderEntity>()
                .eq(OrderEntity::getStatus, STATUS_CANCELLED)
                .eq(OrderEntity::getStockReleased, 0)
                .ge(OrderEntity::getReleaseAttempts, maxAttempts)
                .orderByAsc(OrderEntity::getId)
                .last("limit " + limit));
    }

    /** 查不到返回 null，供需要"判断而不是抛异常"的场景使用 */
    public OrderEntity findByOrderNo(String orderNo) {
        return orderMapper.selectOne(new LambdaQueryWrapper<OrderEntity>().eq(OrderEntity::getOrderNo, orderNo));
    }

    public OrderEntity requireByOrderNo(String orderNo) {
        OrderEntity order =
                orderMapper.selectOne(new LambdaQueryWrapper<OrderEntity>().eq(OrderEntity::getOrderNo, orderNo));
        if (order == null) {
            throw new BizException(ErrorCode.ORDER_NOT_FOUND);
        }
        return order;
    }

    public List<OrderItemEntity> itemsOf(String orderNo) {
        return orderItemMapper.selectList(
                new LambdaQueryWrapper<OrderItemEntity>().eq(OrderItemEntity::getOrderNo, orderNo));
    }

    /**
     * 一次把一页订单的明细都捞回来，按订单号分组。
     *
     * <p>列表接口原来是对每一单调一次 {@link #itemsOf(String)}：一页 25 单就是 25 条 SQL，
     * 实测列表请求期间 {@code t_order_item} 的语句数正好是 25。单条查询走
     * {@code idx_order_no} 只要零点几毫秒，所以看不出慢，但池连接占用和往返次数是 N 倍，
     * 页大小一调大就更明显。
     */
    public Map<String, List<OrderItemEntity>> itemsByOrderNos(Collection<String> orderNos) {
        if (orderNos == null || orderNos.isEmpty()) {
            return Map.of();
        }
        List<OrderItemEntity> all = orderItemMapper.selectList(
                new LambdaQueryWrapper<OrderItemEntity>().in(OrderItemEntity::getOrderNo, orderNos));
        Map<String, List<OrderItemEntity>> grouped = new LinkedHashMap<>();
        for (OrderItemEntity item : all) {
            grouped.computeIfAbsent(item.getOrderNo(), key -> new ArrayList<>()).add(item);
        }
        return grouped;
    }
}
