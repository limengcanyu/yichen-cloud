package com.yichen.product.entity;

import com.baomidou.mybatisplus.annotation.TableName;
import com.yichen.common.data.entity.BaseEntity;
import java.math.BigDecimal;
import lombok.Getter;
import lombok.Setter;

@Getter
@Setter
@TableName("t_product")
public class ProductEntity extends BaseEntity {

    private String name;

    private String category;

    /** 单位：元；金额计算一律使用 BigDecimal，禁止 double */
    private BigDecimal price;

    private String description;

    /** ON_SALE 在售，OFF_SALE 下架 */
    private String status;

    /** 累计销量。由 {@code ORDER_CREATED} 事件异步累加，允许滞后，不能当实时库存用 */
    private Long salesCount;
}
