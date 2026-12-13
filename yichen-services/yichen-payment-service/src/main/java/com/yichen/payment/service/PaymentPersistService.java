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
     * 这时候去问订单状态、去关支付单，纯属添乱。按创建时间正序——最老的先清，
     * 和"存量都堆在头上"的直觉一致。
     *
     * <p>这里**不判断**订单状态。订单在不在、是什么状态，只有订单服务知道，
     * 必须一条一条去问，不能靠本地字段猜。
     *
     * <p><b>为什么排序键是 (create_time, id) 而不是 id</b>：查询条件是
     * {@code status = ? AND create_time < ?}，索引 {@code idx_status_create} 正好提供
     * "status 等值 + create_time 有序"，按它排序时 <b>不需要 filesort</b>，扫到 limit
     * 就停。按 id 排序时索引给不出这个顺序，优化器只能在两个坏方案里挑：
     *
     * <ul>
     *   <li>走 PRIMARY、按 id 正序扫，用 status 过滤——20 万行的表实测 rows≈10 万、22ms；
     *   <li>走 idx_status_create 拿全部候选，再 Sort——500 条候选实测 18.5ms。
     * </ul>
     *
     * 改成 (create_time, id) 之后同一次实测是 0.12ms（索引范围扫，扫到 100 条就停）。
     * 游标也必须跟着变成双列，否则跨批次会重复或漏。
     */
    public List<PaymentEntity> findZombieCandidates(
            long minAgeMinutes, LocalDateTime afterCreateTime, long afterId, int limit) {
        LocalDateTime deadline = LocalDateTime.now().minusMinutes(minAgeMinutes);
        return paymentMapper.selectList(new LambdaQueryWrapper<PaymentEntity>()
                .eq(PaymentEntity::getStatus, STATUS_WAIT_PAY)
                .lt(PaymentEntity::getCreateTime, deadline)
                // 双列游标：create_time 更大的一定在后，create_time 相同时靠 id 分先后
                .and(wrapper -> wrapper.gt(PaymentEntity::getCreateTime, afterCreateTime)
                        .or(inner -> inner.eq(PaymentEntity::getCreateTime, afterCreateTime)
                                .gt(PaymentEntity::getId, afterId)))
                .orderByAsc(PaymentEntity::getCreateTime)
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
     * <p><b>为什么是正序（最老优先），而不是倒序</b>：第五十七轮之前是倒序——最新的单先进第一批。
     * 那时没有 {@code maxAgeMinutes} 上限，倒序是为了绕开"1779 条僵尸占死队头"。上限加上之后
     * 僵尸已经进不了窗口，倒序的理由也就不成立了，而它带来了新问题：
     *
     * <p>渠道慢的时候一轮查不完（一笔一秒、预算 20 秒 = 20 笔）。倒序每轮都从最新的 20 笔开始，
     * 这些单渠道说"没付"、状态不变，下一轮还是它们——最老的那批永远轮不到，30 分钟一到滑出窗口，
     * 回调真丢了也再没人补。正序则相反：被跳过的是最新的单，它们还有时间，等老单处理完或者
     * 滑出窗口之后自然会轮到。
     *
     * <p>但正序必须配游标（{@link PaymentQueryRunner} 存在 Redis 里），否则每轮都从最老的
     * 那笔开始，照样不推进。
     *
     * <p>{@code afterCreateTime} / {@code afterId} 是翻页游标（不含），传 null + 0 表示从头开始。
     */
    public List<PaymentEntity> findStaleWaiting(
            long staleMinutes, long maxAgeMinutes, LocalDateTime afterCreateTime, long afterId, int limit) {
        LocalDateTime now = LocalDateTime.now();
        LambdaQueryWrapper<PaymentEntity> wrapper = new LambdaQueryWrapper<PaymentEntity>()
                .in(PaymentEntity::getStatus, STATUS_WAIT_PAY, STATUS_CLOSED)
                .lt(PaymentEntity::getCreateTime, now.minusMinutes(staleMinutes))
                .ge(PaymentEntity::getCreateTime, now.minusMinutes(maxAgeMinutes));
        if (afterCreateTime != null) {
            // 游标必须和排序键同构：排序按 (create_time, id)，游标只看 id 的话跨秒边界会漏
            wrapper.and(w -> w.gt(PaymentEntity::getCreateTime, afterCreateTime)
                    .or(x -> x.eq(PaymentEntity::getCreateTime, afterCreateTime).gt(PaymentEntity::getId, afterId)));
        }
        wrapper.orderByAsc(PaymentEntity::getCreateTime)
                .orderByAsc(PaymentEntity::getId)
                .last("limit " + limit);
        return paymentMapper.selectList(wrapper);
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
