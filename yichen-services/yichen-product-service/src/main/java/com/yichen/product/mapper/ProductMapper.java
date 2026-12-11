package com.yichen.product.mapper;

import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import com.yichen.product.entity.ProductEntity;
import org.apache.ibatis.annotations.Mapper;
import org.apache.ibatis.annotations.Param;
import org.apache.ibatis.annotations.Update;

@Mapper
public interface ProductMapper extends BaseMapper<ProductEntity> {

    /**
     * 累加销量。用数据库自增而不是"读出来加一再写回"：同一商品的多个订单事件可能被
     * 不同线程同时消费，读改写会丢更新。
     */
    @Update("UPDATE t_product SET sales_count = sales_count + #{quantity} WHERE id = #{productId}")
    int incrementSales(@Param("productId") Long productId, @Param("quantity") int quantity);
}
