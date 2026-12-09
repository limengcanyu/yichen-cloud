package com.yichen.order.job;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.yichen.api.client.PaymentClient;
import com.yichen.api.dto.PaymentInfoDTO;
import com.yichen.common.core.api.Result;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.mapper.OrderMapper;
import com.yichen.order.service.OrderPersistService;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

import java.time.LocalDateTime;
import java.util.List;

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
@ConditionalOnProperty(prefix = "yichen.reconcile.payment", name = "enabled", havingValue = "true",
        matchIfMissing = true)
public class PaymentReconcileJob {

    private static final Logger log = LoggerFactory.getLogger(PaymentReconcileJob.class);
    private static final int BATCH_SIZE = 50;
    private static final long MIN_AGE_MINUTES = 2L;

    private final OrderMapper orderMapper;
    private final OrderPersistService persistService;
    private final PaymentClient paymentClient;

    public PaymentReconcileJob(OrderMapper orderMapper, OrderPersistService persistService,
                               PaymentClient paymentClient) {
        this.orderMapper = orderMapper;
        this.persistService = persistService;
        this.paymentClient = paymentClient;
    }

    @Scheduled(initialDelayString = "${yichen.reconcile.payment.initial-delay:30s}",
            fixedDelayString = "${yichen.reconcile.payment.interval:60s}")
    public void reconcilePaymentStatus() {
        List<OrderEntity> candidates = orderMapper.selectList(new LambdaQueryWrapper<OrderEntity>()
                .eq(OrderEntity::getStatus, "PENDING_PAYMENT")
                .isNotNull(OrderEntity::getPaymentNo)
                .lt(OrderEntity::getCreateTime, LocalDateTime.now().minusMinutes(MIN_AGE_MINUTES))
                .orderByAsc(OrderEntity::getId)
                .last("limit " + BATCH_SIZE));
        if (candidates.isEmpty()) {
            return;
        }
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
                    log.warn("对账补偿：支付成功事件缺失，订单状态已补齐 orderNo={} paymentNo={}",
                            order.getOrderNo(), payment.paymentNo());
                }
            } catch (RuntimeException ex) {
                // 单笔失败不影响整批，下一轮还会捞到
                log.warn("对账补偿失败 orderNo={}", order.getOrderNo(), ex);
            }
        }
        if (fixed > 0) {
            log.info("对账补偿完成 扫描={} 补齐={}", candidates.size(), fixed);
        }
    }
}