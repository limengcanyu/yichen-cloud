package com.yichen.payment.mapper;

import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import com.yichen.payment.entity.PaymentEntity;
import org.apache.ibatis.annotations.Mapper;

@Mapper
public interface PaymentMapper extends BaseMapper<PaymentEntity> {
}