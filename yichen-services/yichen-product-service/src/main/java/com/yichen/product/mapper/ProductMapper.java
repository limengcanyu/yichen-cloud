package com.yichen.product.mapper;

import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import com.yichen.product.entity.ProductEntity;
import org.apache.ibatis.annotations.Mapper;

@Mapper
public interface ProductMapper extends BaseMapper<ProductEntity> {}
