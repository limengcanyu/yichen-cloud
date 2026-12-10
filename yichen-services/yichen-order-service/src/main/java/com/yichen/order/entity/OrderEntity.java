package com.yichen.order.entity;

import com.baomidou.mybatisplus.annotation.TableName;
import com.yichen.common.data.entity.BaseEntity;
import java.math.BigDecimal;
import lombok.Getter;
import lombok.Setter;

@Getter
@Setter
@TableName("t_order")
public class OrderEntity extends BaseEntity {

    private String orderNo;

    private Long userId;

    private BigDecimal totalAmount;

    /** PENDING_PAYMENT 待支付，PAID 已支付，CANCELLED 已取消 */
    private String status;

    private String paymentNo;

    private String remark;

    /** 库存是否已回补：0 未回补，1 已回补。关单后回补失败靠它重试 */
    private Integer stockReleased;

    /** 库存回补失败次数，超过阈值转人工，避免毒单一直占着补偿队列 */
    private Integer releaseAttempts;
}
