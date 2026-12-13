package com.yichen.payment.service;

import com.yichen.api.dto.RefundCreateRequest;
import com.yichen.api.dto.RefundInfoDTO;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.payment.dto.UnsettledRefundItem;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.entity.RefundEntity;
import java.time.LocalDateTime;
import java.time.ZoneId;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.locks.LockSupport;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.stereotype.Service;

/**
 * 退款。典型触发场景：订单已超时关闭，用户却支付成功了——钱在支付侧、货已经回补，
 * 只能退钱。类上不加事务，事务都在 {@link RefundPersistService} 里，渠道调用放在事务外。
 */
@Service
public class RefundService {

    private static final Logger log = LoggerFactory.getLogger(RefundService.class);
    private static final String STATUS_PAID = "PAID";
    private static final String STATUS_REQUIRED = "REQUIRED";
    private static final String STATUS_REFUNDING = "REFUNDING";
    private static final String STATUS_REFUNDED = "REFUNDED";
    private static final String STATUS_FAILED = "FAILED";
    private static final String STATUS_UNKNOWN = "UNKNOWN";
    private static final int MAX_ATTEMPTS = 3;
    private static final int CREATE_MAX_ATTEMPTS = 3;
    private static final long CREATE_RETRY_PAUSE_MS = 50L;

    /** 渠道调用超时后，这条单既不是"退了"也不是"没退"，只能转人工。 */
    private final RefundPersistService persistService;

    private final PaymentPersistService paymentPersistService;
    private final RefundGateway refundGateway;

    /**
     * 渠道调用放在虚拟线程里跑，好给它一个硬上限。
     *
     * <p>虚拟线程执行的是阻塞 IO，不占平台线程；超时后 cancel(true) 能打断 sleep/大部分阻塞调用。
     * 但**打断不等于渠道没受理**——所以超时一律按"结果未知"处理，见 {@link #execute}。
     */
    private final ExecutorService channelExecutor = Executors.newVirtualThreadPerTaskExecutor();

    /**
     * 渠道调用超时。必须严格小于执行租约（{@code RefundPersistService.EXECUTION_LEASE_SECONDS}），
     * 否则租约先过期，别的线程能抢到同一张单再打一次款——就是重复退款。
     */
    private final long channelTimeoutMillis;

    public RefundService(
            RefundPersistService persistService,
            PaymentPersistService paymentPersistService,
            RefundGateway refundGateway,
            @Value("${yichen.refund.channel-timeout-millis:5000}") long channelTimeoutMillis) {
        this.persistService = persistService;
        this.paymentPersistService = paymentPersistService;
        this.refundGateway = refundGateway;
        this.channelTimeoutMillis = channelTimeoutMillis;
        if (channelTimeoutMillis >= RefundPersistService.EXECUTION_LEASE_SECONDS * 1000) {
            // 配错了不启动，比运行起来偶发重复退款好排查
            throw new IllegalStateException("yichen.refund.channel-timeout-millis=" + channelTimeoutMillis
                    + " 不能大于等于执行租约 " + RefundPersistService.EXECUTION_LEASE_SECONDS
                    + " 秒，否则超时前租约已过期，会产生重复退款");
        }
    }

    /**
     * 建退款单（按订单号幂等）。只允许对已支付的支付单退款，
     * 且订单号必须与支付单一致，避免被伪造请求拿去退别人的钱。
     */
    public RefundInfoDTO create(RefundCreateRequest request) {
        PaymentEntity payment = paymentPersistService.requireByPaymentNo(request.paymentNo());
        if (!STATUS_PAID.equals(payment.getStatus())) {
            throw new BizException(ErrorCode.REFUND_STATUS_INVALID, "支付单未支付，不能退款");
        }
        if (!payment.getOrderNo().equals(request.orderNo())) {
            throw new BizException(ErrorCode.REFUND_STATUS_INVALID, "订单号与支付单不匹配");
        }
        // 上限必须是支付单金额。不校验的话调用方传多少就退多少，退 499 对一笔 399 的单也照建，
        // 这是直接的资金损失。下限（>0）由 @Valid 挡，这里只管上界。
        // 允许 amount < 支付金额（部分退款）：退款单按 order_no 唯一，不存在同一单多次退款累加超退。
        if (request.amount().compareTo(payment.getAmount()) > 0) {
            throw new BizException(
                    ErrorCode.REFUND_STATUS_INVALID, "退款金额 " + request.amount() + " 超过支付金额 " + payment.getAmount());
        }

        RefundEntity refund = new RefundEntity();
        refund.setRefundNo("REF"
                + UUID.randomUUID().toString().replace("-", "").substring(0, 20).toUpperCase());
        refund.setOrderNo(request.orderNo());
        refund.setPaymentNo(request.paymentNo());
        refund.setAmount(request.amount());
        refund.setStatus(STATUS_REQUIRED);
        refund.setReason(request.reason());
        refund.setAttempts(0);

        RefundEntity saved = createWithRetry(refund);
        if (saved.getRefundNo().equals(refund.getRefundNo())) {
            log.info(
                    "退款单创建成功 refundNo={} orderNo={} amount={}",
                    saved.getRefundNo(),
                    saved.getOrderNo(),
                    saved.getAmount());
        } else {
            log.info("退款单已存在，复用 refundNo={} orderNo={}", saved.getRefundNo(), saved.getOrderNo());
        }
        return toDto(saved);
    }

    /**
     * 执行退款。幂等：已退款的直接返回；失败累加次数，未到上限保持 REFUNDING 交给定时任务重试，
     * 到上限置 FAILED 转人工，不再自动重试。
     */
    public RefundInfoDTO execute(String refundNo) {
        RefundEntity refund = persistService.requireByRefundNo(refundNo);
        if (STATUS_REFUNDED.equals(refund.getStatus())) {
            return toDto(refund);
        }
        if (STATUS_FAILED.equals(refund.getStatus())) {
            throw new BizException(ErrorCode.REFUND_STATUS_INVALID, "退款失败次数超限，已转人工");
        }
        if (STATUS_UNKNOWN.equals(refund.getStatus())) {
            // 超时未定论的单不能自动重试：可能已经退成功，再打一次就是重复退款
            throw new BizException(ErrorCode.REFUND_STATUS_INVALID, "退款结果未知（渠道超时），需人工对账后再处理");
        }
        // 抢执行租约。并发下（定时重试 + 手工触发同时打进来）只有一个线程能抢到，
        // 其余直接返回当前状态。没这一步的话每个线程都会调一次渠道——实测 20 并发退出去 10 份钱。
        if (!persistService.tryAcquireExecution(refundNo)) {
            log.info("退款单正在被其他线程执行，跳过 refundNo={}", refundNo);
            return toDto(persistService.requireByRefundNo(refundNo));
        }
        try {
            callChannel(refund);
        } catch (ChannelTimeoutException ex) {
            // 关键分支：不知道钱退没退。不做 attempts 上限判断、不置 FAILED，
            // 直接退出自动重试队列，等人工对账。
            int attempts = (refund.getAttempts() == null ? 0 : refund.getAttempts()) + 1;
            persistService.markUnknown(refundNo, attempts, abbreviate(ex.getMessage()));
            log.error("退款渠道超时，结果未知转人工 refundNo={} attempts={} timeout={}ms", refundNo, attempts, channelTimeoutMillis);
            throw new BizException(ErrorCode.REFUND_FAILED, "退款渠道超时，结果未知，已转人工对账");
        } catch (RuntimeException ex) {
            int attempts = (refund.getAttempts() == null ? 0 : refund.getAttempts()) + 1;
            String status = attempts >= MAX_ATTEMPTS ? STATUS_FAILED : STATUS_REFUNDING;
            persistService.recordFailure(refundNo, attempts, status, abbreviate(ex.getMessage()));
            log.error("退款执行失败 refundNo={} attempts={} status={}", refundNo, attempts, status, ex);
            if (STATUS_FAILED.equals(status)) {
                throw new BizException(ErrorCode.REFUND_FAILED, "退款失败次数超限，已转人工处理");
            }
            throw new BizException(ErrorCode.REFUND_FAILED, "退款失败，稍后自动重试");
        }
        // 条件更新失败说明这张单在租约过期后被别人改过（罕见，但会真实发生），
        // 不能再打「退款完成」的日志，否则排查时会被误导
        if (persistService.markRefunded(refundNo, LocalDateTime.now())) {
            log.info("退款完成 refundNo={} orderNo={} amount={}", refundNo, refund.getOrderNo(), refund.getAmount());
        } else {
            log.warn("退款单状态已被并发修改，跳过写回 refundNo={}", refundNo);
        }
        return toDto(persistService.requireByRefundNo(refundNo));
    }

    /**
     * 调渠道，带硬超时。超时抛 {@link ChannelTimeoutException}，其它异常原样抛。
     *
     * <p>future.cancel(true) 只是发中断信号：渠道可能已经受理了这笔退款。所以调用方必须把超时
     * 当"结果未知"，不能当"失败"。
     */
    private void callChannel(RefundEntity refund) {
        Future<?> future = channelExecutor.submit(
                () -> refundGateway.refund(refund.getRefundNo(), refund.getPaymentNo(), refund.getAmount()));
        try {
            future.get(channelTimeoutMillis, TimeUnit.MILLISECONDS);
        } catch (TimeoutException ex) {
            future.cancel(true);
            throw new ChannelTimeoutException("渠道调用超过 " + channelTimeoutMillis + " 毫秒未返回");
        } catch (InterruptedException ex) {
            Thread.currentThread().interrupt();
            future.cancel(true);
            throw new ChannelTimeoutException("等待渠道结果时被中断");
        } catch (ExecutionException ex) {
            Throwable cause = ex.getCause();
            if (cause instanceof RuntimeException runtimeException) {
                throw runtimeException;
            }
            throw new IllegalStateException(cause);
        }
    }

    /** 渠道调用超时。单独的类型，因为它在业务上不等于失败 */
    static class ChannelTimeoutException extends RuntimeException {
        ChannelTimeoutException(String message) {
            super(message);
        }
    }

    /**
     * 人工收尾"结果未知"的单。
     *
     * <p>只认 REFUNDED / FAILED 两种落点，也只从 UNKNOWN 改——正在自动重试的单不能被这里改掉。
     * 落成 FAILED 后不再自动重试（attempts 已经到过上限或人工判断渠道确实没退），
     * 需要再退只能重新发起。
     */
    public RefundInfoDTO resolveUnknown(String refundNo, String status, String note) {
        if (!STATUS_REFUNDED.equals(status) && !STATUS_FAILED.equals(status)) {
            throw new BizException(ErrorCode.REFUND_STATUS_INVALID, "只能落成 REFUNDED 或 FAILED");
        }
        LocalDateTime refundTime = STATUS_REFUNDED.equals(status) ? LocalDateTime.now() : null;
        if (!persistService.resolveUnknown(refundNo, status, refundTime)) {
            throw new BizException(ErrorCode.REFUND_STATUS_INVALID, "该退款单不在结果未知状态，不能这样收尾");
        }
        if (note != null && !note.isBlank()) {
            log.info("人工收尾退款单 refundNo={} 落点={} 备注={}", refundNo, status, note);
        }
        return toDto(persistService.requireByRefundNo(refundNo));
    }

    public long countUnknown() {
        return persistService.countUnknown();
    }

    /**
     * 人工把 {@code FAILED} 的退款单重新打开，交给自动重试再走一遍。
     *
     * <p>为什么需要它：{@code execute} 碰到 FAILED 直接拒绝，自动重试也永远不捞 FAILED——
     * 也就是说这张单在系统里是死的。人工去渠道后台确认"可以退、上次只是被临时拒绝"之后，
     * 原来没有任何办法让它再跑一次，只能改库。这个接口就是那个入口。
     *
     * <p>只认 FAILED：REFUNDED 重开等于重复退款；UNKNOWN 必须先用 {@code resolve} 定性
     * （可能已经退了）；REQUIRED/REFUNDING 本来就会被自动重试捞，不需要重开。
     */
    public RefundInfoDTO reopen(String refundNo) {
        RefundEntity refund = persistService.requireByRefundNo(refundNo);
        if (!STATUS_FAILED.equals(refund.getStatus())) {
            throw new BizException(
                    ErrorCode.REFUND_STATUS_INVALID, "只有失败转人工（FAILED）的退款单能重新打开，当前=" + refund.getStatus());
        }
        if (!persistService.reopenFailed(refundNo)) {
            throw new BizException(ErrorCode.REFUND_STATUS_INVALID, "退款单状态已被并发修改，请刷新后重试");
        }
        log.info(
                "退款单重新打开 refundNo={} orderNo={} 原 attempts={} 原失败原因={}",
                refundNo,
                refund.getOrderNo(),
                refund.getAttempts(),
                refund.getFailReason());
        return toDto(persistService.requireByRefundNo(refundNo));
    }

    /** 悬着的退款单清单（UNKNOWN / FAILED），运维照着这个逐笔收尾 */
    public List<UnsettledRefundItem> listUnsettled(int limit) {
        return persistService.findUnsettled(limit).stream()
                .map(refund -> new UnsettledRefundItem(
                        refund.getRefundNo(),
                        refund.getOrderNo(),
                        refund.getPaymentNo(),
                        refund.getAmount(),
                        refund.getStatus(),
                        refund.getAttempts(),
                        refund.getFailReason(),
                        refund.getUpdateTime()))
                .toList();
    }

    public long countUnsettled() {
        return persistService.countUnsettled();
    }

    /** 按订单号查退款单，没有返回 null（运维排查用） */
    public RefundInfoDTO getByOrderNo(String orderNo) {
        RefundEntity refund = persistService.findByOrderNo(orderNo);
        return refund == null ? null : toDto(refund);
    }

    private RefundEntity createWithRetry(RefundEntity refund) {
        DuplicateKeyException conflict = null;
        for (int attempt = 1; attempt <= CREATE_MAX_ATTEMPTS; attempt++) {
            try {
                return persistService.createOrReuse(refund);
            } catch (DuplicateKeyException ex) {
                // 并发建单撞唯一键：换新事务再查一次就能看到对方已提交的退款单
                conflict = ex;
                log.info("退款建单并发冲突，重试 attempt={} orderNo={}", attempt, refund.getOrderNo());
                LockSupport.parkNanos(CREATE_RETRY_PAUSE_MS * 1_000_000L);
            }
        }
        throw conflict;
    }

    private String abbreviate(String message) {
        if (message == null) {
            return null;
        }
        return message.length() > 190 ? message.substring(0, 190) : message;
    }

    private RefundInfoDTO toDto(RefundEntity refund) {
        return new RefundInfoDTO(
                refund.getRefundNo(),
                refund.getOrderNo(),
                refund.getPaymentNo(),
                refund.getAmount(),
                refund.getStatus(),
                refund.getAttempts(),
                refund.getRefundTime() == null
                        ? null
                        : refund.getRefundTime().atZone(ZoneId.systemDefault()).toInstant());
    }
}
