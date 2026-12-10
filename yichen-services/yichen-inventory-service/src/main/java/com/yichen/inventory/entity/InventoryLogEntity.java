package com.yichen.inventory.entity;

import com.baomidou.mybatisplus.annotation.TableName;
import com.yichen.common.data.entity.BaseEntity;
import lombok.Getter;
import lombok.Setter;

/**
 * 库存流水。扣减与回滚都要留痕，用于对账和问题回溯。
 */
@Getter
@Setter
@TableName("t_inventory_log")
public class InventoryLogEntity extends BaseEntity {

    private String orderNo;

    private Long productId;

    private Integer quantity;

    /** DEDUCT 扣减，ROLLBACK 回滚 */
    private String type;
}
