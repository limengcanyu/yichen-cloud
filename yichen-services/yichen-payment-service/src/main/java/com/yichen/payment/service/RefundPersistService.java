package com.yichen.payment.service;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.baomidou.mybatisplus.core.conditions.update.LambdaUpdateWrapper;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.payment.entity.RefundEntity;
import com.yichen.payment.mapper.RefundMapper;
import java.time.LocalDateTime;
import java.util.List;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/**
 * 退款单持久化。只有短事务，远程退款调用一律放在事务外。
 */
@Service
public class RefundPersistService {

    private static final String STATUS_REQUIRED = "REQUIRED";
    private static final String STATUS_REFUNDING = "REFUNDING";
    private static final String STATUS_REFUNDED = "REFUNDED";

    /** 执行租约时长，够一次渠道调用往返，又不至于进程崩了之后卡太久 */
    private static final long EXECUTION_LEASE_SECONDS = 60;

    private final RefundMapper refundMapper;

    public RefundPersistService(RefundMapper refundMapper) {
        this.refundMapper = refundMapper;
    }

    /**
     * 建退款单。同一订单已有退款单时直接复用，保证"重复的支付事件不会退两次"。
     * 并发下会撞 {@code uk_order_no}，原样抛出 DuplicateKeyException，由调用方在新事务里重试。
     */
    @Transactional(rollbackFor = Exception.class)
    public RefundEntity createOrReuse(RefundEntity refund) {
        RefundEntity exists = findByOrderNo(refund.getOrderNo());
        if (exists != null) {
            return exists;
        }
        refundMapper.insert(refund);
        return refund;
    }

    /**
     * 抢占执行权：调渠道之前必须先抢到租约。
     *
     * <p>一条 UPDATE 里同时判定「状态未终态」和「租约为空或已过期」，并发进来的线程只有一个
     * 能把 executing_until 写进去，其余全部返回 false。租约 60 秒到期，
     * 进程半路挂掉也不会把这张单永久卡住。
     */
    @Transactional(rollbackFor = Exception.class)
    public boolean tryAcquireExecution(String refundNo) {
        LocalDateTime now = LocalDateTime.now();
        int rows = refundMapper.update(
                null,
                new LambdaUpdateWrapper<RefundEntity>()
                        .eq(RefundEntity::getRefundNo, refundNo)
                        .in(RefundEntity::getStatus, STATUS_REQUIRED, STATUS_REFUNDING)
                        .and(w ->
                                w.isNull(RefundEntity::getExecutingUntil).or().lt(RefundEntity::getExecutingUntil, now))
                        .set(RefundEntity::getExecutingUntil, now.plusSeconds(EXECUTION_LEASE_SECONDS)));
        return rows > 0;
    }

    /** 条件更新：只有未完成的退款单能置为已退款，重复执行不会覆盖退款时间 */
    @Transactional(rollbackFor = Exception.class)
    public boolean markRefunded(String refundNo, LocalDateTime refundTime) {
        int rows = refundMapper.update(
                null,
                new LambdaUpdateWrapper<RefundEntity>()
                        .eq(RefundEntity::getRefundNo, refundNo)
                        .in(RefundEntity::getStatus, STATUS_REQUIRED, STATUS_REFUNDING)
                        .set(RefundEntity::getStatus, STATUS_REFUNDED)
                        .set(RefundEntity::getRefundTime, refundTime)
                        .set(RefundEntity::getFailReason, null)
                        .set(RefundEntity::getExecutingUntil, null));
        return rows > 0;
    }

    /** 记录一次失败：累加次数，超过阈值置 FAILED 等人工 */
    @Transactional(rollbackFor = Exception.class)
    public void recordFailure(String refundNo, int attempts, String status, String failReason) {
        refundMapper.update(
                null,
                new LambdaUpdateWrapper<RefundEntity>()
                        .eq(RefundEntity::getRefundNo, refundNo)
                        .in(RefundEntity::getStatus, STATUS_REQUIRED, STATUS_REFUNDING)
                        .set(RefundEntity::getAttempts, attempts)
                        .set(RefundEntity::getStatus, status)
                        .set(RefundEntity::getFailReason, failReason)
                        .set(RefundEntity::getExecutingUntil, null));
    }

    public RefundEntity requireByRefundNo(String refundNo) {
        RefundEntity refund =
                refundMapper.selectOne(new LambdaQueryWrapper<RefundEntity>().eq(RefundEntity::getRefundNo, refundNo));
        if (refund == null) {
            throw new BizException(ErrorCode.REFUND_NOT_FOUND);
        }
        return refund;
    }

    public RefundEntity findByOrderNo(String orderNo) {
        return refundMapper.selectOne(new LambdaQueryWrapper<RefundEntity>()
                .eq(RefundEntity::getOrderNo, orderNo)
                .last("limit 1"));
    }

    /** 待处理的退款单（含上次失败的），失败次数未达上限才会被捞出来 */
    public List<RefundEntity> findRetryable(int maxAttempts, int limit) {
        return refundMapper.selectList(new LambdaQueryWrapper<RefundEntity>()
                .in(RefundEntity::getStatus, STATUS_REQUIRED, STATUS_REFUNDING)
                .lt(RefundEntity::getAttempts, maxAttempts)
                .orderByAsc(RefundEntity::getId)
                .last("limit " + limit));
    }
}
