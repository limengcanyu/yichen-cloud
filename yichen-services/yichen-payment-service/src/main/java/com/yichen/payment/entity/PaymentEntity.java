package com.yichen.payment.entity;

import com.baomidou.mybatisplus.annotation.TableName;
import com.yichen.common.data.entity.BaseEntity;
import lombok.Getter;
import lombok.Setter;

import java.math.BigDecimal;
import java.time.LocalDateTime;

@Getter
@Setter
@TableName("t_payment")
public class PaymentEntity extends BaseEntity {

    private String paymentNo;

    private String orderNo;

    private Long userId;

    private BigDecimal amount;

    /** WAIT_PAY 待支付，PAID 已支付，CLOSED 已关闭 */
    private String status;

    private LocalDateTime payTime;

    /** 支付渠道，如 mock / wechat / alipay */
    private String channel;

    /** 渠道流水号，用于对账与查重 */
    private String channelTradeNo;
}