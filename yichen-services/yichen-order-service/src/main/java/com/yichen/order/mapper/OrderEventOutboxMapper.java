package com.yichen.order.mapper;

import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import com.yichen.order.entity.OrderEventOutboxEntity;
import java.time.LocalDateTime;
import org.apache.ibatis.annotations.Delete;
import org.apache.ibatis.annotations.Mapper;
import org.apache.ibatis.annotations.Param;

@Mapper
public interface OrderEventOutboxMapper extends BaseMapper<OrderEventOutboxEntity> {

    /**
     * 物理删掉一批过期的已投递事件。
     *
     * <p>不能用 {@code BaseMapper#delete}：实体基类上的 {@code @TableLogic} 会把它改写成
     * {@code UPDATE ... SET deleted = 1}——行还在表里，保留期一过只是"看不见"，
     * 表该长多长还长多长，清理就白做了。这里写死 DELETE，后缀 limit 分批，
     * 走 {@code idx_due(status, next_retry_time, id)} 的前缀。
     */
    @Delete("DELETE FROM t_order_event_outbox"
            + " WHERE status = 'SENT' AND update_time < #{cutoff}"
            + " ORDER BY id LIMIT #{limit}")
    int purgeSentBefore(@Param("cutoff") LocalDateTime cutoff, @Param("limit") int limit);
}
