package com.yichen.order.mapper;

import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import com.yichen.order.entity.OrderEventOutboxEntity;
import org.apache.ibatis.annotations.Mapper;

@Mapper
public interface OrderEventOutboxMapper extends BaseMapper<OrderEventOutboxEntity> {}
