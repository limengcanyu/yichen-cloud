package com.yichen.payment.service;

import com.yichen.api.dto.PaymentCloseResult;
import com.yichen.api.dto.PaymentCreateRequest;
import com.yichen.api.dto.PaymentCreateResponse;
import com.yichen.api.dto.PaymentInfoDTO;
import com.yichen.api.event.PaymentSucceededPayload;
import com.yichen.common.core.context.UserContext;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.mq.event.EventEnvelope;
import com.yichen.common.mq.event.KafkaTopics;
import com.yichen.common.mq.publisher.DomainEventPublisher;
import com.yichen.payment.callback.PaymentCallbackAck;
import com.yichen.payment.channel.ChannelQueryGateway;
import com.yichen.payment.channel.ChannelTradeResult;
import com.yichen.payment.dto.PaymentResponse;
import com.yichen.payment.entity.PaymentEntity;
import jakarta.annotation.PostConstruct;
import java.math.BigDecimal;
import java.time.LocalDateTime;
import java.time.ZoneId;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.locks.LockSupport;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.stereotype.Service;

/**
 * 支付单。真实场景由第三方支付渠道下发支付链接，这里用模拟链接代替，
 * 支付结果通过回调接口推进状态并发送事件，订单服务消费后置为已支付。
 *
 * <p>注意：类上不加 {@code @Transactional}。事务在 {@code PaymentPersistService} 里，
 * 事件在事务提交后发送，避免"消息发了、事务回滚"导致订单变成已支付而支付单没落库。
 */
@Service
public class PaymentService {

    private static final Logger log = LoggerFactory.getLogger(PaymentService.class);
    private static final String STATUS_WAIT_PAY = "WAIT_PAY";
    private static final String STATUS_PAID = "PAID";
    private static final String STATUS_CLOSED = "CLOSED";
    private static final String CHANNEL_MANUAL = "MOCK_MANUAL";
    /** 关单时查渠道发现已收款，用这个渠道名落库，和回调补付区分开 */
    private static final String CHANNEL_QUERY = "MOCK_QUERY";

    private static final int CREATE_MAX_ATTEMPTS = 3;
    private static final long CREATE_RETRY_PAUSE_MS = 50L;

    private final PaymentPersistService persistService;
    private final DomainEventPublisher eventPublisher;
    private final ChannelQueryGateway channelQueryGateway;

    /**
     * 模拟支付开关。默认开启是为了本地一键跑通，生产必须置 false：
     * 关掉之后支付结果只能来自渠道回调（带签名），谁也点不出一个已支付订单。
     */
    @Value("${yichen.payment.mock-pay-enabled:true}")
    private boolean mockPayEnabled = true;

    public PaymentService(
            PaymentPersistService persistService,
            DomainEventPublisher eventPublisher,
            ChannelQueryGateway channelQueryGateway) {
        this.persistService = persistService;
        this.eventPublisher = eventPublisher;
        this.channelQueryGateway = channelQueryGateway;
    }

    /**
     * 创建支付单。同一订单重复创建时复用未支付单，并发下由唯一索引兜底。
     */
    public PaymentCreateResponse create(PaymentCreateRequest request) {
        PaymentEntity payment = new PaymentEntity();
        payment.setPaymentNo("PAY"
                + UUID.randomUUID().toString().replace("-", "").substring(0, 20).toUpperCase());
        payment.setOrderNo(request.orderNo());
        payment.setUserId(request.userId());
        payment.setAmount(request.amount());
        payment.setStatus(STATUS_WAIT_PAY);

        PaymentEntity saved = createWithRetry(payment);
        if (!saved.getPaymentNo().equals(payment.getPaymentNo())) {
            log.info("复用未支付单 paymentNo={} orderNo={}", saved.getPaymentNo(), saved.getOrderNo());
        } else {
            log.info("支付单创建成功 paymentNo={} orderNo={}", saved.getPaymentNo(), saved.getOrderNo());
        }
        return new PaymentCreateResponse(saved.getPaymentNo(), payUrl(saved.getPaymentNo()), saved.getStatus());
    }

    @PostConstruct
    void warnIfMockPayEnabled() {
        if (mockPayEnabled) {
            log.warn("模拟支付入口已开启（yichen.payment.mock-pay-enabled=true）：仅限本地/测试环境，生产环境务必关闭");
        }
    }

    /**
     * 模拟支付。真实项目这里是渠道异步回调入口，本地用它替代"用户完成付款"这一步，
     * 因此必须能被关掉——否则任何人都能把自己的订单点成已支付。
     * 幂等：条件更新只对 WAIT_PAY 生效，重复回调不会重复发事件。
     */
    public PaymentResponse mockPay(String paymentNo) {
        if (!mockPayEnabled) {
            throw new BizException(ErrorCode.FORBIDDEN, "模拟支付入口已关闭，请通过支付渠道回调完成支付");
        }
        PaymentEntity payment = persistService.requireByPaymentNo(paymentNo);
        Long currentUserId = UserContext.requireUserId();
        if (!payment.getUserId().equals(currentUserId) && !UserContext.require().isAdmin()) {
            throw new BizException(ErrorCode.FORBIDDEN, "无权操作他人支付单");
        }
        if (STATUS_PAID.equals(payment.getStatus())) {
            return toResponse(payment);
        }
        if (!STATUS_WAIT_PAY.equals(payment.getStatus())) {
            throw new BizException(ErrorCode.PAYMENT_STATUS_INVALID);
        }

        LocalDateTime payTime = LocalDateTime.now();
        boolean changed = persistService.markPaidIfWaiting(paymentNo, payTime, CHANNEL_MANUAL, null);
        if (!changed) {
            // 并发回调已经处理过：直接返回最新状态，不重复发事件
            log.info("支付回调重复，跳过事件发送 paymentNo={}", paymentNo);
            return toResponse(persistService.requireByPaymentNo(paymentNo));
        }

        payment.setStatus(STATUS_PAID);
        payment.setPayTime(payTime);
        publishSucceeded(payment);
        log.info("支付成功 paymentNo={} orderNo={}", paymentNo, payment.getOrderNo());
        return toResponse(payment);
    }

    /**
     * 渠道回调推进支付成功。调用方（{@code PaymentCallbackService}）已完成验签，
     * 这里只负责：金额核对 → 状态幂等 → 条件更新 → 事务提交后发事件。
     */
    public PaymentCallbackAck applyChannelPaid(
            String channel, String paymentNo, String channelTradeNo, BigDecimal amount) {
        PaymentEntity payment = persistService.requireByPaymentNo(paymentNo);
        if (payment.getAmount().compareTo(amount) != 0) {
            throw new BizException(
                    ErrorCode.PAYMENT_AMOUNT_MISMATCH, "回调金额与支付单不一致：支付单 " + payment.getAmount() + "，通知 " + amount);
        }
        if (STATUS_PAID.equals(payment.getStatus())) {
            // 渠道重试的正常表现：已经处理过，不再发事件
            log.info("支付单已支付，回调幂等返回 paymentNo={} channel={}", paymentNo, channel);
            return ack(payment, true);
        }
        if (STATUS_CLOSED.equals(payment.getStatus())) {
            // 关单时问过渠道、当时确实没收到钱，之后用户又付了（收银台没关、回调迟到）。
            // 不能一拒了之：钱在渠道，账上"已关闭"就再没人会去退它。
            // 拉回 PAID 并发事件，订单侧发现订单已取消会自动建退款单。
            LocalDateTime closedPayTime = LocalDateTime.now();
            boolean revived = persistService.markPaidFromClosed(paymentNo, closedPayTime, channel, channelTradeNo);
            if (!revived) {
                log.info("已关闭支付单状态被并发改动 paymentNo={}", paymentNo);
                return ack(persistService.requireByPaymentNo(paymentNo), true);
            }
            payment.setStatus(STATUS_PAID);
            payment.setPayTime(closedPayTime);
            payment.setChannel(channel);
            payment.setChannelTradeNo(channelTradeNo);
            publishSucceeded(payment);
            log.warn(
                    "已关闭的支付单收到款项，改判为已支付并发事件（订单侧会退款） paymentNo={} orderNo={} channel={}",
                    paymentNo,
                    payment.getOrderNo(),
                    channel);
            return ack(payment, false);
        }
        if (!STATUS_WAIT_PAY.equals(payment.getStatus())) {
            throw new BizException(ErrorCode.PAYMENT_STATUS_INVALID);
        }

        LocalDateTime payTime = LocalDateTime.now();
        boolean changed = persistService.markPaidIfWaiting(paymentNo, payTime, channel, channelTradeNo);
        if (!changed) {
            log.info("支付单已被并发回调处理 paymentNo={}", paymentNo);
            return ack(persistService.requireByPaymentNo(paymentNo), true);
        }
        payment.setStatus(STATUS_PAID);
        payment.setPayTime(payTime);
        payment.setChannel(channel);
        payment.setChannelTradeNo(channelTradeNo);
        publishSucceeded(payment);
        log.info(
                "渠道回调置为已支付 paymentNo={} orderNo={} channel={} channelTradeNo={}",
                paymentNo,
                payment.getOrderNo(),
                channel,
                channelTradeNo);
        return ack(payment, false);
    }

    public PaymentResponse getByPaymentNo(String paymentNo) {
        return toResponse(persistService.requireByPaymentNo(paymentNo));
    }

    /** 对账查询：按订单号取支付单（同一订单非 CLOSED 的只有一条） */
    public PaymentInfoDTO getInfoByOrderNo(String orderNo) {
        PaymentEntity payment = persistService.findByOrderNo(orderNo);
        if (payment == null) {
            return null;
        }
        return new PaymentInfoDTO(
                payment.getPaymentNo(),
                payment.getOrderNo(),
                payment.getAmount(),
                payment.getStatus(),
                payment.getPayTime() == null
                        ? null
                        : payment.getPayTime().atZone(ZoneId.systemDefault()).toInstant());
    }

    /**
     * 关单前关闭支付单：一次调用同时回答"能不能关"和"把支付单关掉"。
     *
     * <p>顺序是<b>先问渠道、后改库</b>。只查库不行：库里 WAIT_PAY 不代表渠道没收到钱，
     * 回调可能正在路上。渠道说收了钱就补成 PAID 返回给调用方，让它改去补付；
     * 渠道说没收到，才把支付单条件更新成 CLOSED——此后任何回调打进来都会被
     * {@link #applyChannelPaid} 判成状态非法，不会出现"订单关了、支付单还开着"。
     *
     * <p>渠道查询本身失败（网络、对方 5xx）时抛 {@code SERVICE_UNAVAILABLE}：
     * 关单任务会跳过这一单等下一轮。宁可晚关，也不能在状态不明时关掉一笔可能已付款的单。
     *
     * <p>幂等：已 PAID / 已 CLOSED 直接返回当前状态，重复调用不会改变任何东西。
     */
    public PaymentCloseResult closeForOrder(String orderNo) {
        PaymentEntity payment = persistService.findByOrderNo(orderNo);
        if (payment == null) {
            return null;
        }
        if (!STATUS_WAIT_PAY.equals(payment.getStatus())) {
            return toCloseResult(payment, false);
        }
        Optional<ChannelTradeResult> trade = queryChannel(payment.getPaymentNo());
        if (trade.isPresent() && trade.get().paid()) {
            // 钱已经到渠道了：不关单，走补付。金额不符时 applyChannelPaid 会抛，交给关单任务跳过
            applyChannelPaid(
                    CHANNEL_QUERY,
                    payment.getPaymentNo(),
                    trade.get().tradeNo(),
                    trade.get().amount());
            log.warn("关单前查渠道发现已收款，改为补付 orderNo={} paymentNo={}", orderNo, payment.getPaymentNo());
            return toCloseResult(persistService.requireByPaymentNo(payment.getPaymentNo()), false);
        }
        boolean closed = persistService.markClosedIfWaiting(payment.getPaymentNo());
        if (closed) {
            log.info("超时关单前关闭支付单 paymentNo={} orderNo={}", payment.getPaymentNo(), orderNo);
            return new PaymentCloseResult(
                    payment.getPaymentNo(), payment.getOrderNo(), payment.getAmount(), STATUS_CLOSED, true);
        }
        // 0 行说明状态被并发改掉了：回查真实状态，绝不假设
        return toCloseResult(persistService.requireByPaymentNo(payment.getPaymentNo()), false);
    }

    private Optional<ChannelTradeResult> queryChannel(String paymentNo) {
        try {
            return channelQueryGateway.queryPaid(paymentNo);
        } catch (RuntimeException ex) {
            log.error("关单前查渠道失败 paymentNo={}", paymentNo, ex);
            throw new BizException(ErrorCode.SERVICE_UNAVAILABLE, "渠道查单失败，无法确认支付状态");
        }
    }

    private PaymentCloseResult toCloseResult(PaymentEntity payment, boolean closed) {
        return new PaymentCloseResult(
                payment.getPaymentNo(), payment.getOrderNo(), payment.getAmount(), payment.getStatus(), closed);
    }

    /**
     * 唯一键冲突说明有并发建单：每次重试都是新事务，第二次进来就能查到对方已提交的单据。
     * 冲突本身是正常的并发结果，不该让用户看到 500。
     */
    private PaymentEntity createWithRetry(PaymentEntity payment) {
        DuplicateKeyException conflict = null;
        for (int attempt = 1; attempt <= CREATE_MAX_ATTEMPTS; attempt++) {
            try {
                return persistService.createOrReuse(payment);
            } catch (DuplicateKeyException ex) {
                conflict = ex;
                log.info("建单并发冲突，重试 attempt={} orderNo={}", attempt, payment.getOrderNo());
                LockSupport.parkNanos(CREATE_RETRY_PAUSE_MS * 1_000_000L);
            }
        }
        throw conflict;
    }

    /**
     * 发支付成功事件。失败只记日志，不能让回调返回 500。
     *
     * <p>支付单此时已经是 PAID 并提交了，事件发不出去不代表这次支付没成功；
     * 抛出去会让渠道收到 500 后不断重试，而重试打进来同样是幂等返回。
     * 事件丢失由订单侧 PaymentReconcileJob 对账兜底。
     *
     * <p>实测：Kafka 容器挂掉时原来这里抛 TimeoutException，回调直接 500。
     */
    private void publishSucceeded(PaymentEntity payment) {
        PaymentSucceededPayload payload = new PaymentSucceededPayload(
                payment.getPaymentNo(),
                payment.getOrderNo(),
                payment.getAmount(),
                payment.getPayTime().atZone(ZoneId.systemDefault()).toInstant());
        try {
            eventPublisher.publish(
                    KafkaTopics.PAYMENT_SUCCEEDED,
                    EventEnvelope.of("PAYMENT_SUCCEEDED", payment.getOrderNo(), payload));
        } catch (RuntimeException ex) {
            log.error("支付成功事件发送失败 paymentNo={} orderNo={}", payment.getPaymentNo(), payment.getOrderNo(), ex);
        }
    }

    private PaymentCallbackAck ack(PaymentEntity payment, boolean duplicated) {
        return new PaymentCallbackAck(
                payment.getPaymentNo(),
                payment.getOrderNo(),
                payment.getAmount(),
                payment.getStatus(),
                true,
                duplicated);
    }

    private String payUrl(String paymentNo) {
        return "https://pay.mock.local/cashier?paymentNo=" + paymentNo;
    }

    private PaymentResponse toResponse(PaymentEntity payment) {
        return new PaymentResponse(
                payment.getPaymentNo(),
                payment.getOrderNo(),
                payment.getAmount(),
                payment.getStatus(),
                payment.getPayTime());
    }
}
