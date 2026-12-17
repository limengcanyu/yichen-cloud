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

    private static final String STATUS_UNKNOWN = "UNKNOWN";
    private static final String STATUS_REQUIRED = "REQUIRED";
    private static final String STATUS_REFUNDING = "REFUNDING";
    private static final String STATUS_REFUNDED = "REFUNDED";
    /** 重试到上限转人工。这个状态不再被 findRetryable 捞，只能人看 */
    private static final String STATUS_FAILED = "FAILED";

    /** 执行租约时长，够一次渠道调用往返，又不至于进程崩了之后卡太久 */
    /** 执行租约秒数。渠道超时必须比它小，见 RefundService 构造器里的校验 */
    static final long EXECUTION_LEASE_SECONDS = 60;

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

    /**
     * 渠道调用超时：我们不知道钱到底退没退。
     *
     * <p>不能当普通失败处理——普通失败下一轮还会自动重试，可"可能已经退成功"的单再打一次就是
     * 重复退款。所以单独一个状态，退出自动重试队列，只能人工对账后收尾。
     */
    @Transactional(rollbackFor = Exception.class)
    public void markUnknown(String refundNo, int attempts, String failReason) {
        refundMapper.update(
                null,
                new LambdaUpdateWrapper<RefundEntity>()
                        .eq(RefundEntity::getRefundNo, refundNo)
                        .in(RefundEntity::getStatus, STATUS_REQUIRED, STATUS_REFUNDING)
                        .set(RefundEntity::getAttempts, attempts)
                        .set(RefundEntity::getStatus, STATUS_UNKNOWN)
                        .set(RefundEntity::getFailReason, failReason)
                        .set(RefundEntity::getExecutingUntil, null));
    }

    /** 人工确认结果未知的单：只允许从 UNKNOWN 改，避免误改正在自动重试的单 */
    @Transactional(rollbackFor = Exception.class)
    public boolean resolveUnknown(String refundNo, String status, LocalDateTime refundTime) {
        return resolveUnknown(refundNo, status, refundTime, null);
    }

    /**
     * 同上，多一个落定说明。自动查单定性时把「谁定的、依据是什么」写进 {@code fail_reason}——
     * 这张单以后被人翻出来，必须能一眼看出是渠道确认的还是人猜的。
     */
    @Transactional(rollbackFor = Exception.class)
    public boolean resolveUnknown(String refundNo, String status, LocalDateTime refundTime, String note) {
        LambdaUpdateWrapper<RefundEntity> wrapper = new LambdaUpdateWrapper<RefundEntity>()
                .eq(RefundEntity::getRefundNo, refundNo)
                .eq(RefundEntity::getStatus, STATUS_UNKNOWN)
                .set(RefundEntity::getStatus, status)
                .set(RefundEntity::getExecutingUntil, null);
        if (refundTime != null) {
            wrapper.set(RefundEntity::getRefundTime, refundTime);
        }
        if (note != null && !note.isBlank()) {
            wrapper.set(RefundEntity::getFailReason, note);
        }
        return refundMapper.update(null, wrapper) > 0;
    }

    /**
     * 自动查单的扫描集合：{@code UNKNOWN} 且已经悬了至少 {@code minAgeMinutes} 分钟。
     *
     * <p>按 {@code update_time} 倒序。和付款侧正序正好相反，原因见 docs/design/refund-auto-query.md：
     * 退款没有时间窗，正序 + limit 会让最老的一批查不到的单永久占住窗口。
     */
    public List<RefundEntity> findUnknownOlderThan(long minAgeMinutes, int limit) {
        return refundMapper.selectList(new LambdaQueryWrapper<RefundEntity>()
                .eq(RefundEntity::getStatus, STATUS_UNKNOWN)
                .le(RefundEntity::getUpdateTime, LocalDateTime.now().minusMinutes(minAgeMinutes))
                .orderByDesc(RefundEntity::getUpdateTime)
                .orderByDesc(RefundEntity::getId)
                .last("limit " + limit));
    }

    /**
     * 还在自动重试队列里的单：{@code REQUIRED}（待退）+ {@code REFUNDING}（上一轮没退完）。
     *
     * <p>和 {@code countUnsettled()} 是同一张表的两半：那边是"自动重试已经不管了"，
     * 这边是"自动重试应该管、但可能压根没在管"。重试任务停掉的时候，单子会永远停在 {@code REFUNDING}，
     * 两个悬单状态一个都不占——`YichenRefundUnsettled` 完全看不见它。
     */
    public long countInflight() {
        return refundMapper.selectCount(
                new LambdaQueryWrapper<RefundEntity>().in(RefundEntity::getStatus, STATUS_REQUIRED, STATUS_REFUNDING));
    }

    /** 结果未知的单有几笔（运维看一眼就知道要不要动手） */
    public long countUnknown() {
        return refundMapper.selectCount(
                new LambdaQueryWrapper<RefundEntity>().eq(RefundEntity::getStatus, STATUS_UNKNOWN));
    }

    /**
     * 悬着的退款单：{@code UNKNOWN}（渠道超时、不知道钱退没退）和 {@code FAILED}（重试到上限转人工）。
     *
     * <p>这两种状态都不在 {@code findRetryable} 的候选里，也没有别的地方统计它们——
     * 原来的 {@code countUnknown()} 只给一个数字，连是哪几笔都不知道。按 update_time 升序，
     * 卡得最久的排最前面。
     */
    public List<RefundEntity> findUnsettled(int limit) {
        return refundMapper.selectList(new LambdaQueryWrapper<RefundEntity>()
                .in(RefundEntity::getStatus, STATUS_UNKNOWN, STATUS_FAILED)
                .orderByAsc(RefundEntity::getUpdateTime)
                .orderByAsc(RefundEntity::getId)
                .last("limit " + limit));
    }

    /** 悬单总数：每轮重试结束后打一条告警用，不用把清单全捞出来 */
    public long countUnsettled() {
        return refundMapper.selectCount(
                new LambdaQueryWrapper<RefundEntity>().in(RefundEntity::getStatus, STATUS_UNKNOWN, STATUS_FAILED));
    }

    /**
     * 把 FAILED 的单重新打开：状态回 {@code REQUIRED}、尝试次数归零、清掉失败原因和租约。
     *
     * <p>必须是条件更新（{@code AND status='FAILED'}）：两个运维同时点"重开"，或者重开的一瞬间
     * 别的线程刚好把它改成别的状态，只有一方能改成功，不会把已经退成功的单打回待退款。
     */
    public boolean reopenFailed(String refundNo) {
        return refundMapper.update(
                        null,
                        new LambdaUpdateWrapper<RefundEntity>()
                                .eq(RefundEntity::getRefundNo, refundNo)
                                .eq(RefundEntity::getStatus, STATUS_FAILED)
                                .set(RefundEntity::getStatus, STATUS_REQUIRED)
                                .set(RefundEntity::getAttempts, 0)
                                .set(RefundEntity::getFailReason, null)
                                .set(RefundEntity::getExecutingUntil, null))
                > 0;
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
    /**
     * 捞一批可以重试的退款单。
     *
     * <p>排序键是 {@code update_time} 而不是 {@code id}。id 永不变，队头那批单一旦长期失败
     * （渠道持续拒绝、或每轮预算只够做前几笔），它们会永远占住 limit 的位置，后面的单饿死。
     * {@code update_time} 每次状态变化都会刷新（表上是 ON UPDATE CURRENT_TIMESTAMP，
     * 抢执行租约也刷新），所以失败一次就自动排到队尾——天然轮转。
     *
     * <p>{@code minGapSeconds} 再排除"刚动过"的单：否则一张单失败后下一轮立刻又被选中，
     * 等于没轮到别人。
     */
    public List<RefundEntity> findRetryable(int maxAttempts, int limit, int minGapSeconds) {
        LocalDateTime before = LocalDateTime.now().minusSeconds(Math.max(minGapSeconds, 0));
        return refundMapper.selectList(new LambdaQueryWrapper<RefundEntity>()
                .in(RefundEntity::getStatus, STATUS_REQUIRED, STATUS_REFUNDING)
                .lt(RefundEntity::getAttempts, maxAttempts)
                .lt(RefundEntity::getUpdateTime, before)
                .orderByAsc(RefundEntity::getUpdateTime)
                .orderByAsc(RefundEntity::getId)
                .last("limit " + limit));
    }
}
