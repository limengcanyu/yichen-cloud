package com.yichen.payment.entity;

import com.baomidou.mybatisplus.annotation.TableName;
import com.yichen.common.data.entity.BaseEntity;
import lombok.Getter;
import lombok.Setter;

import java.math.BigDecimal;
import java.time.LocalDateTime;

@Getter
@Setter
@TableName("t_refund")
public class RefundEntity extends BaseEntity {

    private String refundNo;

    private String orderNo;

    private String paymentNo;

    private BigDecimal amount;

    /** REQUIRED 待退款，REFUNDING 退款中，REFUNDED 已退款，FAILED 转人工 */
    private String status;

    private String reason;

    /** 已尝试次数，超过阈值置 FAILED，不再自动重试 */
    private Integer attempts;

    private String failReason;

    private LocalDateTime refundTime;
}
