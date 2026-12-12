package com.yichen.payment.entity;

import com.baomidou.mybatisplus.annotation.TableName;
import com.yichen.common.data.entity.BaseEntity;
import lombok.Getter;
import lombok.Setter;

/** 支付单状态流水：这条单为什么变成现在这个状态 */
@Getter
@Setter
@TableName("t_payment_status_log")
public class PaymentStatusLogEntity extends BaseEntity {

    private String paymentNo;

    private String orderNo;

    private String fromStatus;

    private String toStatus;

    /** ORDER_CANCELLED / ORDER_MISSING / CALLBACK / QUERY / CLOSE */
    private String reason;
}
