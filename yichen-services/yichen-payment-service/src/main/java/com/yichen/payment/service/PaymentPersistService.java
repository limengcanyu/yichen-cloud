package com.yichen.payment.service;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.baomidou.mybatisplus.core.conditions.update.LambdaUpdateWrapper;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.entity.PaymentStatusLogEntity;
import com.yichen.payment.mapper.PaymentMapper;
import com.yichen.payment.mapper.PaymentStatusLogMapper;
import java.time.LocalDateTime;
import java.util.List;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/**
 * 支付单持久化。只有短事务，事件发布放在事务外（见 {@code PaymentService#mockPay}），
 * 避免"消息发出去了、事务回滚了"的双写不一致。
 */
@Service
public class PaymentPersistService {

    private static final String STATUS_WAIT_PAY = "WAIT_PAY";
    private static final String STATUS_PAID = "PAID";
    private static final String STATUS_CLOSED = "CLOSED";

    private final PaymentMapper paymentMapper;
    private final PaymentStatusLogMapper statusLogMapper;

    public PaymentPersistService(PaymentMapper paymentMapper, PaymentStatusLogMapper statusLogMapper) {
        this.paymentMapper = paymentMapper;
        this.statusLogMapper = statusLogMapper;
    }

    /**
     * 创建支付单（不含并发冲突处理）。
     * 并发下后到的线程会撞 {@code uk_order_status(order_no,status)} 唯一键，
     * 这里让 DuplicateKeyException 原样抛出：必须在事务回滚之后重新发起一次查询，
     * 在同一个事务里回查可能读不到对方尚未提交的行。重试逻辑见 {@code PaymentService#create}。
     */
    @Transactional(rollbackFor = Exception.class)
    public PaymentEntity createOrReuse(PaymentEntity payment) {
        PaymentEntity exists = waitingOf(payment.getOrderNo());
        if (exists != null) {
            return exists;
        }
        paymentMapper.insert(payment);
        return payment;
    }

    /**
     * 条件更新：只有 WAIT_PAY 才能推进到 PAID。
     * 返回受影响行数，0 表示已被其它回调处理过，调用方据此决定是否发事件（保证事件只发一次）。
     */
    @Transactional(rollbackFor = Exception.class)
    public boolean markPaidIfWaiting(String paymentNo, LocalDateTime payTime, String channel, String channelTradeNo) {
        int rows = paymentMapper.update(
                null,
                new LambdaUpdateWrapper<PaymentEntity>()
                        .eq(PaymentEntity::getPaymentNo, paymentNo)
                        .eq(PaymentEntity::getStatus, STATUS_WAIT_PAY)
                        .set(PaymentEntity::getStatus, STATUS_PAID)
                        .set(PaymentEntity::getPayTime, payTime)
                        .set(PaymentEntity::getChannel, channel)
                        .set(PaymentEntity::getChannelTradeNo, channelTradeNo));
        return rows > 0;
    }

    /**
     * 捞出"订单已经没了、支付单还挂着 WAIT_PAY"的候选单，给存量清理用。
     *
     * <p>只查足够老的（{@code minAgeMinutes} 之外）：刚建的单正在被用户付款，
     * 这时候去问订单状态、去关支付单，纯属添乱。正序从最老的开始——存量的都在头上，
     * 清完一批少一批。
     *
     * <p>这里**不判断**订单状态。订单在不在、是什么状态，只有订单服务知道，
     * 必须一条一条去问，不能靠本地字段猜。
     */
    public List<PaymentEntity> findZombieCandidates(long minAgeMinutes, long afterId, int limit) {
        LocalDateTime deadline = LocalDateTime.now().minusMinutes(minAgeMinutes);
        return paymentMapper.selectList(new LambdaQueryWrapper<PaymentEntity>()
                .eq(PaymentEntity::getStatus, STATUS_WAIT_PAY)
                .lt(PaymentEntity::getCreateTime, deadline)
                .gt(PaymentEntity::getId, afterId)
                .orderByAsc(PaymentEntity::getId)
                .last("limit " + limit));
    }

    /**
     * 把僵尸支付单关掉，并留一条流水：改状态和记流水在同一个事务里。
     *
     * <p>条件更新只对 WAIT_PAY 生效：清理任务跑得慢，期间用户真付了钱，这里会返回 0 行，
     * 回调那条路已经把它推进成 PAID，不能覆盖。
     */
    @Transactional(rollbackFor = Exception.class)
    public boolean closeAsZombie(PaymentEntity payment, String reason) {
        int rows = paymentMapper.update(
                null,
                new LambdaUpdateWrapper<PaymentEntity>()
                        .eq(PaymentEntity::getPaymentNo, payment.getPaymentNo())
                        .eq(PaymentEntity::getStatus, STATUS_WAIT_PAY)
                        .set(PaymentEntity::getStatus, STATUS_CLOSED));
        if (rows == 0) {
            return false;
        }
        PaymentStatusLogEntity log = new PaymentStatusLogEntity();
        log.setPaymentNo(payment.getPaymentNo());
        log.setOrderNo(payment.getOrderNo());
        log.setFromStatus(STATUS_WAIT_PAY);
        log.setToStatus(STATUS_CLOSED);
        log.setReason(reason);
        statusLogMapper.insert(log);
        return true;
    }

    /**
     * 已关闭的支付单又收到了钱：CLOSED → PAID。
     *
     * <p>这不是"状态倒退"，是事实追认：关单那一刻渠道确实没收到钱，之后用户又付了
     * （收银台没关、渠道延迟、回调迟到）。如果不认，钱在渠道、账上却是"已关闭"，
     * 谁也退不了它。推进到 PAID 并发出事件，订单侧发现订单已取消就会自动建退款单。
     */
    @Transactional(rollbackFor = Exception.class)
    public boolean markPaidFromClosed(String paymentNo, LocalDateTime payTime, String channel, String channelTradeNo) {
        int rows = paymentMapper.update(
                null,
                new LambdaUpdateWrapper<PaymentEntity>()
                        .eq(PaymentEntity::getPaymentNo, paymentNo)
                        .eq(PaymentEntity::getStatus, STATUS_CLOSED)
                        .set(PaymentEntity::getStatus, STATUS_PAID)
                        .set(PaymentEntity::getPayTime, payTime)
                        .set(PaymentEntity::getChannel, channel)
                        .set(PaymentEntity::getChannelTradeNo, channelTradeNo));
        return rows > 0;
    }

    /**
     * 关单前把支付单关死：只有 WAIT_PAY 能推进到 CLOSED。
     *
     * <p>和 {@link #markPaidIfWaiting} 用同一套条件更新：谁先到谁赢。回调先到 → 这里是 0 行，
     * 调用方回查状态看到 PAID 就不关单；这里先到 → 回调打进来会被
     * {@code PaymentService#applyChannelPaid} 判成状态非法，钱只能走退款。
     */
    @Transactional(rollbackFor = Exception.class)
    public boolean markClosedIfWaiting(String paymentNo) {
        int rows = paymentMapper.update(
                null,
                new LambdaUpdateWrapper<PaymentEntity>()
                        .eq(PaymentEntity::getPaymentNo, paymentNo)
                        .eq(PaymentEntity::getStatus, STATUS_WAIT_PAY)
                        .set(PaymentEntity::getStatus, STATUS_CLOSED));
        return rows > 0;
    }

    /**
     * 建单超过 N 分钟仍待支付的单子，给主动查单用。
     * 只查"冷却过"的，避免用户正在收银台输入时被反复查单。
     */
    /**
     * 捞出"该去渠道问一下"的支付单：待支付的，以及<b>已关闭的</b>。
     *
     * <p>为什么连 CLOSED 也要问：关单那一刻问过渠道说没收到钱，但用户之后又付了
     * （收银台没关、渠道延迟）。只扫 WAIT_PAY 的话，这些钱彻底没人管——账上写着"已关闭"，
     * 渠道里躺着一笔款。扫到了会走 {@code applyChannelPaid} 的 CLOSED 分支改判为 PAID，
     * 订单侧自动退款。多打几次渠道接口，换的是不漏钱。
     *
     * <p>两个边界都必须有：
     *
     * <ul>
     *   <li>{@code staleMinutes} 下限：刚建的单用户可能正在付，问了也是白问。
     *   <li>{@code maxAgeMinutes} 上限：订单 15 分钟就超时关单了，比这老得多的单早就没意义。
     *       更要紧的是它挡住了历史僵尸——库里曾积压 1779 条"订单已取消、支付单还 WAIT_PAY"的记录，
     *       不设上限的话它们永远占着队伍头部。
     * </ul>
     *
     * <p><b>为什么是倒序</b>：曾经用 {@code orderByAsc(id) + limit 50}，积压 1784 条时新单排在
     * 第 1784 位，每轮捞到的都是同一批老单，回调真丢了也永远补不上——而这条丢的就是用户的钱。
     * 改倒序后从最新的单开始问，前几批就能覆盖到真正需要注意的那批。
     *
     * <p>{@code beforeId} 是翻页游标（不含），传 0 表示从最新开始。
     */
    public List<PaymentEntity> findStaleWaiting(
            long staleMinutes, long maxAgeMinutes, LocalDateTime beforeCreateTime, long beforeId, int limit) {
        LocalDateTime now = LocalDateTime.now();
        LambdaQueryWrapper<PaymentEntity> wrapper = new LambdaQueryWrapper<PaymentEntity>()
                .in(PaymentEntity::getStatus, STATUS_WAIT_PAY, STATUS_CLOSED)
                .lt(PaymentEntity::getCreateTime, now.minusMinutes(staleMinutes))
                .ge(PaymentEntity::getCreateTime, now.minusMinutes(maxAgeMinutes));
        if (beforeCreateTime != null) {
            // 翻页游标必须和排序键一致：排序按 (create_time, id)，游标还只看 id 的话，
            // 跨秒边界的单会被跳过或重复
            wrapper.and(w -> w.lt(PaymentEntity::getCreateTime, beforeCreateTime)
                    .or(x ->
                            x.eq(PaymentEntity::getCreateTime, beforeCreateTime).lt(PaymentEntity::getId, beforeId)));
        }
        wrapper.orderByDesc(PaymentEntity::getCreateTime)
                .orderByDesc(PaymentEntity::getId)
                .last("limit " + limit);
        return paymentMapper.selectList(wrapper);
    }

    /** 窗口内待支付单总数，用于判断是否已经扫完一圈 */
    public long countStaleWaiting(long staleMinutes, long maxAgeMinutes) {
        LocalDateTime now = LocalDateTime.now();
        return paymentMapper.selectCount(new LambdaQueryWrapper<PaymentEntity>()
                .in(PaymentEntity::getStatus, STATUS_WAIT_PAY, STATUS_CLOSED)
                .lt(PaymentEntity::getCreateTime, now.minusMinutes(staleMinutes))
                .ge(PaymentEntity::getCreateTime, now.minusMinutes(maxAgeMinutes)));
    }

    public PaymentEntity requireByPaymentNo(String paymentNo) {
        PaymentEntity payment = paymentMapper.selectOne(
                new LambdaQueryWrapper<PaymentEntity>().eq(PaymentEntity::getPaymentNo, paymentNo));
        if (payment == null) {
            throw new BizException(ErrorCode.PAYMENT_NOT_FOUND);
        }
        return payment;
    }

    /** 对账用：按订单号取最新一条支付单（待支付优先，其次已支付/已关闭） */
    public PaymentEntity findByOrderNo(String orderNo) {
        return paymentMapper.selectOne(new LambdaQueryWrapper<PaymentEntity>()
                .eq(PaymentEntity::getOrderNo, orderNo)
                .orderByDesc(PaymentEntity::getId)
                .last("limit 1"));
    }

    private PaymentEntity waitingOf(String orderNo) {
        return paymentMapper.selectOne(new LambdaQueryWrapper<PaymentEntity>()
                .eq(PaymentEntity::getOrderNo, orderNo)
                .eq(PaymentEntity::getStatus, STATUS_WAIT_PAY)
                .last("limit 1"));
    }
}
