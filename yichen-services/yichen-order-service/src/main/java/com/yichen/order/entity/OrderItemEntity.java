package com.yichen.order.entity;

import com.baomidou.mybatisplus.annotation.TableName;
import com.yichen.common.data.entity.BaseEntity;
import java.math.BigDecimal;
import lombok.Getter;
import lombok.Setter;

/**
 * 订单明细保存商品快照（名称、单价），商品后续改价不影响历史订单。
 */
@Getter
@Setter
@TableName("t_order_item")
public class OrderItemEntity extends BaseEntity {

    private String orderNo;

    private Long productId;

    private String productName;

    private BigDecimal price;

    private Integer quantity;
}
