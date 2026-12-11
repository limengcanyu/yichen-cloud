package com.yichen.product.service;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.baomidou.mybatisplus.extension.plugins.pagination.Page;
import com.yichen.api.dto.ProductDTO;
import com.yichen.common.cache.CacheKeys;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.api.PageQuery;
import com.yichen.common.core.api.PageResult;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.data.support.PageConverter;
import com.yichen.product.dto.ProductCreateRequest;
import com.yichen.product.dto.ProductResponse;
import com.yichen.product.entity.ProductEntity;
import com.yichen.product.mapper.ProductMapper;
import java.time.Duration;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

@Service
public class ProductService {

    private static final Logger log = LoggerFactory.getLogger(ProductService.class);
    private static final Duration PRODUCT_CACHE_TTL = Duration.ofMinutes(10);
    private static final String STATUS_ON_SALE = "ON_SALE";
    private static final String STATUS_OFF_SALE = "OFF_SALE";

    private final ProductMapper productMapper;
    private final RedisCacheHelper cacheHelper;

    public ProductService(ProductMapper productMapper, RedisCacheHelper cacheHelper) {
        this.productMapper = productMapper;
        this.cacheHelper = cacheHelper;
    }

    @Transactional(rollbackFor = Exception.class)
    public Long create(ProductCreateRequest request) {
        ProductEntity entity = new ProductEntity();
        entity.setName(request.name());
        entity.setCategory(request.category());
        entity.setPrice(request.price());
        entity.setDescription(request.description());
        entity.setStatus(STATUS_ON_SALE);
        productMapper.insert(entity);
        log.info("商品创建成功 productId={}", entity.getId());
        return entity.getId();
    }

    public ProductResponse getById(Long id) {
        return cacheHelper.get(CacheKeys.product(id), ProductResponse.class).orElseGet(() -> {
            ProductEntity entity = requireProduct(id);
            ProductResponse response = toResponse(entity);
            cacheHelper.set(CacheKeys.product(id), response, PRODUCT_CACHE_TTL);
            return response;
        });
    }

    public PageResult<ProductResponse> page(PageQuery query, String keyword) {
        LambdaQueryWrapper<ProductEntity> wrapper = new LambdaQueryWrapper<ProductEntity>()
                .like(keyword != null && !keyword.isBlank(), ProductEntity::getName, keyword)
                .orderByDesc(ProductEntity::getId);
        Page<ProductEntity> result = productMapper.selectPage(new Page<>(query.pageNum(), query.pageSize()), wrapper);
        return PageConverter.toPageResult(result, this::toResponse);
    }

    @Transactional(rollbackFor = Exception.class)
    public void changeStatus(Long id, String status) {
        if (!STATUS_ON_SALE.equals(status) && !STATUS_OFF_SALE.equals(status)) {
            throw new BizException(ErrorCode.BAD_REQUEST, "非法的商品状态：" + status);
        }
        ProductEntity entity = requireProduct(id);
        entity.setStatus(status);
        productMapper.updateById(entity);
        cacheHelper.delete(CacheKeys.product(id));
    }

    /**
     * 内部接口：供订单服务在下单时获取商品快照（名称、价格、可售状态）。
     */
    public ProductDTO getSnapshot(Long id) {
        ProductEntity entity = requireProduct(id);
        return new ProductDTO(entity.getId(), entity.getName(), entity.getPrice(), entity.getStatus());
    }

    private ProductEntity requireProduct(Long id) {
        ProductEntity entity = productMapper.selectById(id);
        if (entity == null) {
            throw new BizException(ErrorCode.PRODUCT_NOT_FOUND);
        }
        return entity;
    }

    private ProductResponse toResponse(ProductEntity entity) {
        return new ProductResponse(
                entity.getId(),
                entity.getName(),
                entity.getCategory(),
                entity.getPrice(),
                entity.getDescription(),
                entity.getStatus(),
                entity.getSalesCount() == null ? 0L : entity.getSalesCount());
    }
}
