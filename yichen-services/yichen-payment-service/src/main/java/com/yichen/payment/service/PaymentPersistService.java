package com.yichen.payment.service;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.baomidou.mybatisplus.core.conditions.update.LambdaUpdateWrapper;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.mapper.PaymentMapper;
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

    private final PaymentMapper paymentMapper;

    public PaymentPersistService(PaymentMapper paymentMapper) {
        this.paymentMapper = paymentMapper;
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
     * 建单超过 N 分钟仍待支付的单子，给主动查单用。
     * 只查"冷却过"的，避免用户正在收银台输入时被反复查单。
     */
    public List<PaymentEntity> findStaleWaiting(long staleMinutes, int limit) {
        LocalDateTime threshold = LocalDateTime.now().minusMinutes(staleMinutes);
        return paymentMapper.selectList(new LambdaQueryWrapper<PaymentEntity>()
                .eq(PaymentEntity::getStatus, STATUS_WAIT_PAY)
                .lt(PaymentEntity::getCreateTime, threshold)
                .orderByAsc(PaymentEntity::getId)
                .last("limit " + limit));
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
