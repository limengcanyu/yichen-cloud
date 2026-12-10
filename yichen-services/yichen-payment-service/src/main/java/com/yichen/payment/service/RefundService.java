package com.yichen.payment.service;

import com.yichen.api.dto.RefundCreateRequest;
import com.yichen.api.dto.RefundInfoDTO;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.entity.RefundEntity;
import java.time.LocalDateTime;
import java.time.ZoneId;
import java.util.UUID;
import java.util.concurrent.locks.LockSupport;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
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
    private static final int MAX_ATTEMPTS = 3;
    private static final int CREATE_MAX_ATTEMPTS = 3;
    private static final long CREATE_RETRY_PAUSE_MS = 50L;

    private final RefundPersistService persistService;
    private final PaymentPersistService paymentPersistService;
    private final RefundGateway refundGateway;

    public RefundService(
            RefundPersistService persistService,
            PaymentPersistService paymentPersistService,
            RefundGateway refundGateway) {
        this.persistService = persistService;
        this.paymentPersistService = paymentPersistService;
        this.refundGateway = refundGateway;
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
        // 抢执行租约。并发下（定时重试 + 手工触发同时打进来）只有一个线程能抢到，
        // 其余直接返回当前状态。没这一步的话每个线程都会调一次渠道——实测 20 并发退出去 10 份钱。
        if (!persistService.tryAcquireExecution(refundNo)) {
            log.info("退款单正在被其他线程执行，跳过 refundNo={}", refundNo);
            return toDto(persistService.requireByRefundNo(refundNo));
        }
        try {
            refundGateway.refund(refund.getRefundNo(), refund.getPaymentNo(), refund.getAmount());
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
