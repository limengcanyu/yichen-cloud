package com.yichen.inventory.mapper;

import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import com.yichen.inventory.entity.InventoryEntity;
import org.apache.ibatis.annotations.Mapper;
import org.apache.ibatis.annotations.Param;
import org.apache.ibatis.annotations.Update;

@Mapper
public interface InventoryMapper extends BaseMapper<InventoryEntity> {

    /**
     * 原子扣减：把"查库存 → 判断够不够 → 改"三步压成一条 SQL，由数据库保证不超卖。
     *
     * <p>原来的 updateById 靠 version 乐观锁，20 个并发抢 5 件时 19 个都会冲突，
     * 重试 3 次也未必抢得到——压测里表现为 17 个请求失败。条件更新下 available >= quantity
     * 由数据库在行锁内判定，抢不到的请求直接返回 0，语义就是"库存不足"，不需要重试。
     *
     * <p>version 手动 +1：这条 SQL 绕过了 MyBatis-Plus 的乐观锁插件，不同步 version
     * 会让之后用 updateById 的地方全部更新失败。
     *
     * @return 1 表示扣减成功，0 表示库存不足（或被逻辑删除）
     */
    @Update("update t_inventory set available = available - #{quantity}, version = version + 1, "
            + "update_time = now() where product_id = #{productId} and available >= #{quantity} and deleted = 0")
    int deductAvailable(@Param("productId") Long productId, @Param("quantity") int quantity);

    /** 原子回补，与 {@link #deductAvailable} 对称 */
    @Update("update t_inventory set available = available + #{quantity}, version = version + 1, "
            + "update_time = now() where product_id = #{productId} and deleted = 0")
    int increaseAvailable(@Param("productId") Long productId, @Param("quantity") int quantity);
}
