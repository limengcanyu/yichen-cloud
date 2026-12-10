package com.yichen.inventory.entity;

import com.baomidou.mybatisplus.annotation.TableName;
import com.yichen.common.data.entity.BaseEntity;
import lombok.Getter;
import lombok.Setter;

@Getter
@Setter
@TableName("t_inventory")
public class InventoryEntity extends BaseEntity {

    private Long productId;

    /** 可售库存 */
    private Integer available;

    /** 已锁定库存（预占但未确认） */
    private Integer locked;
}
