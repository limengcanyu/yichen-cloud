package com.yichen.order.job;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.yichen.api.client.PaymentClient;
import com.yichen.api.dto.PaymentInfoDTO;
import com.yichen.common.core.api.Result;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.mapper.OrderMapper;
import com.yichen.order.service.OrderPersistService;
import java.time.LocalDateTime;
import java.util.List;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * 支付结果对账补偿。
 *
 * <p>Kafka 事件可能因为 Broker 抖动、消费失败进死信而没送达，订单就会一直停在
 * {@code PENDING_PAYMENT}。这里每 60 秒捞一批"已建支付单、超过 2 分钟仍未支付"的订单，
 * 直接问支付服务要真实状态，已支付的补齐订单状态（{@code markPaid} 本身幂等）。
 *
 * <p>只做补偿、不做关单：超时未支付是否关单涉及库存释放策略，留给业务确认后单独实现。
 */
@Component
@ConditionalOnProperty(
        prefix = "yichen.reconcile.payment",
        name = "enabled",
        havingValue = "true",
        matchIfMissing = true)
public class PaymentReconcileJob {

    private static final Logger log = LoggerFactory.getLogger(PaymentReconcileJob.class);
    private static final int BATCH_SIZE = 50;
    private static final long MIN_AGE_MINUTES = 2L;

    /**
     * 单次执行最多连续补几批。
     *
     * <p>只补一批的话吞吐被锁死在 {@code BATCH_SIZE / interval} = 50 单/分钟，而实测单批
     * 50 单只需 0.3~0.7 秒，60 秒周期里几乎全程空闲。下单能力是每分钟数百单，一旦事件
     * 大面积丢失，积压永远追不上，订单会在补完之前先被超时关单。这里在单次执行内连续
     * 补多批，把吞吐提高到只受 Feign 速度限制。
     */
    private static final int MAX_BATCHES_PER_RUN = 10;

    /** 单次执行的时间预算，防止积压极大时长时间占用调度线程、也避免拖到下一轮开始 */
    private static final long MAX_DURATION_MILLIS = 20_000L;

    private final OrderMapper orderMapper;
    private final OrderPersistService persistService;
    private final PaymentClient paymentClient;

    public PaymentReconcileJob(
            OrderMapper orderMapper, OrderPersistService persistService, PaymentClient paymentClient) {
        this.orderMapper = orderMapper;
        this.persistService = persistService;
        this.paymentClient = paymentClient;
    }

    @Scheduled(
            initialDelayString = "${yichen.reconcile.payment.initial-delay:30s}",
            fixedDelayString = "${yichen.reconcile.payment.interval:60s}")
    public void reconcilePaymentStatus() {
        long deadline = System.currentTimeMillis() + MAX_DURATION_MILLIS;
        // 按 id 递增游标翻页：一轮里不重复捞同一批，未支付的订单也不会把后面的堵死
        long cursor = 0L;
        int scanned = 0;
        int fixed = 0;
        for (int batch = 0; batch < MAX_BATCHES_PER_RUN; batch++) {
            List<OrderEntity> candidates = fetchBatch(cursor);
            if (candidates.isEmpty()) {
                break;
            }
            scanned += candidates.size();
            fixed += reconcile(candidates);
            Long lastId = candidates.get(candidates.size() - 1).getId();
            if (candidates.size() < BATCH_SIZE) {
                break;
            }
            if (lastId == null || lastId <= 0L) {
                // 主键异常时无法继续翻页，宁可停下也不要拿同一批反复重试
                log.warn("对账补偿游标异常，提前结束本轮 lastId={}", lastId);
                break;
            }
            cursor = lastId;
            if (System.currentTimeMillis() >= deadline) {
                log.warn("对账补偿超出单次时间预算，剩余积压留给下一轮 已扫描={} 已补齐={}", scanned, fixed);
                break;
            }
        }
        if (fixed > 0) {
            log.info("对账补偿完成 扫描={} 补齐={}", scanned, fixed);
        }
    }

    private List<OrderEntity> fetchBatch(long cursor) {
        return orderMapper.selectList(new LambdaQueryWrapper<OrderEntity>()
                .eq(OrderEntity::getStatus, "PENDING_PAYMENT")
                .isNotNull(OrderEntity::getPaymentNo)
                .lt(OrderEntity::getCreateTime, LocalDateTime.now().minusMinutes(MIN_AGE_MINUTES))
                .gt(OrderEntity::getId, cursor)
                .orderByAsc(OrderEntity::getId)
                .last("limit " + BATCH_SIZE));
    }

    private int reconcile(List<OrderEntity> candidates) {
        int fixed = 0;
        for (OrderEntity order : candidates) {
            try {
                Result<PaymentInfoDTO> result = paymentClient.getByOrderNo(order.getOrderNo());
                PaymentInfoDTO payment = result == null ? null : result.data();
                if (payment == null || !"PAID".equals(payment.status())) {
                    continue;
                }
                if (persistService.markPaid(order.getOrderNo(), payment.paymentNo())) {
                    fixed++;
                    log.warn("对账补偿：支付成功事件缺失，订单状态已补齐 orderNo={} paymentNo={}", order.getOrderNo(), payment.paymentNo());
                }
            } catch (RuntimeException ex) {
                // 单笔失败不影响整批，下一轮还会捞到
                log.warn("对账补偿失败 orderNo={}", order.getOrderNo(), ex);
            }
        }
        return fixed;
    }
}
