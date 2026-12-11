package com.yichen.product.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.baomidou.mybatisplus.extension.plugins.pagination.Page;
import com.yichen.api.dto.ProductDTO;
import com.yichen.common.cache.CacheKeys;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.api.PageQuery;
import com.yichen.common.core.api.PageResult;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.product.dto.ProductCreateRequest;
import com.yichen.product.dto.ProductResponse;
import com.yichen.product.entity.ProductEntity;
import com.yichen.product.mapper.ProductMapper;
import java.math.BigDecimal;
import java.time.Duration;
import java.util.List;
import java.util.Optional;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.ArgumentCaptor;
import org.mockito.InjectMocks;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;

@ExtendWith(MockitoExtension.class)
class ProductServiceTest {

    @Mock
    private ProductMapper productMapper;

    @Mock
    private RedisCacheHelper cacheHelper;

    @InjectMocks
    private ProductService productService;

    // ---------- 创建 ----------

    @Test
    void should_create_product_as_on_sale() {
        when(productMapper.insert(any(ProductEntity.class))).thenAnswer(invocation -> {
            invocation.getArgument(0, ProductEntity.class).setId(2001L);
            return 1;
        });

        Long id = productService.create(new ProductCreateRequest("机械键盘", "外设", new BigDecimal("399.00"), "87 键"));

        assertThat(id).isEqualTo(2001L);
        ArgumentCaptor<ProductEntity> captor = ArgumentCaptor.forClass(ProductEntity.class);
        verify(productMapper).insert(captor.capture());
        ProductEntity saved = captor.getValue();
        assertThat(saved.getName()).isEqualTo("机械键盘");
        // 新建商品必须直接上架，否则下单链路查不到可售状态
        assertThat(saved.getStatus()).isEqualTo("ON_SALE");
        assertThat(saved.getPrice()).isEqualByComparingTo("399.00");
    }

    // ---------- 详情与缓存 ----------

    @Test
    void should_return_cached_product_without_hitting_database() {
        ProductResponse cached = new ProductResponse(1L, "机械键盘", "外设", new BigDecimal("399.00"), "87 键", "ON_SALE", 0L);
        when(cacheHelper.get(any(), any())).thenReturn(Optional.of(cached));

        assertThat(productService.getById(1L)).isSameAs(cached);

        verify(productMapper, never()).selectById(any());
    }

    @Test
    void should_load_and_cache_product_when_cache_missed() {
        when(cacheHelper.get(any(), any())).thenReturn(Optional.empty());
        when(productMapper.selectById(1L)).thenReturn(product(1L, "ON_SALE"));

        ProductResponse response = productService.getById(1L);

        assertThat(response.name()).isEqualTo("机械键盘");
        assertThat(response.status()).isEqualTo("ON_SALE");
        verify(cacheHelper).set(eq(CacheKeys.product(1L)), any(ProductResponse.class), any(Duration.class));
    }

    @Test
    void should_throw_when_product_missing() {
        when(cacheHelper.get(any(), any())).thenReturn(Optional.empty());
        when(productMapper.selectById(404L)).thenReturn(null);

        assertThatThrownBy(() -> productService.getById(404L))
                .isInstanceOf(BizException.class)
                .satisfies(ex ->
                        assertThat(((BizException) ex).getCode()).isEqualTo(ErrorCode.PRODUCT_NOT_FOUND.getCode()));

        verify(cacheHelper, never()).set(any(), any(), any());
    }

    @Test
    void should_convert_page_result() {
        Page<ProductEntity> page = new Page<>(1, 10);
        page.setRecords(List.of(product(1L, "ON_SALE"), product(2L, "OFF_SALE")));
        page.setTotal(2L);
        when(productMapper.selectPage(any(), any())).thenReturn(page);

        PageResult<ProductResponse> result = productService.page(PageQuery.of(1, 10), null);

        assertThat(result.records()).extracting(ProductResponse::status).containsExactly("ON_SALE", "OFF_SALE");
        assertThat(result.total()).isEqualTo(2L);
    }

    // ---------- 状态切换 ----------

    @Test
    void should_reject_unknown_status() {
        assertThatThrownBy(() -> productService.changeStatus(1L, "SOLD_OUT"))
                .isInstanceOf(BizException.class)
                .satisfies(ex -> assertThat(((BizException) ex).getCode()).isEqualTo(ErrorCode.BAD_REQUEST.getCode()));

        // 状态非法时不该碰数据库
        verify(productMapper, never()).selectById(any());
        verify(productMapper, never()).updateById(any(ProductEntity.class));
    }

    @Test
    void should_change_status_and_evict_cached_detail() {
        ProductEntity entity = product(1L, "ON_SALE");
        when(productMapper.selectById(1L)).thenReturn(entity);

        productService.changeStatus(1L, "OFF_SALE");

        assertThat(entity.getStatus()).isEqualTo("OFF_SALE");
        verify(productMapper).updateById(entity);
        // 不删缓存的话，下架后详情还会返回旧状态，前端仍能下单
        verify(cacheHelper).delete(CacheKeys.product(1L));
    }

    @Test
    void should_throw_when_changing_status_of_missing_product() {
        when(productMapper.selectById(404L)).thenReturn(null);

        assertThatThrownBy(() -> productService.changeStatus(404L, "OFF_SALE"))
                .isInstanceOf(BizException.class)
                .satisfies(ex ->
                        assertThat(((BizException) ex).getCode()).isEqualTo(ErrorCode.PRODUCT_NOT_FOUND.getCode()));

        verify(cacheHelper, never()).delete(any());
    }

    // ---------- 内部快照 ----------

    @Test
    void should_return_snapshot_for_order_service() {
        when(productMapper.selectById(1L)).thenReturn(product(1L, "ON_SALE"));

        ProductDTO snapshot = productService.getSnapshot(1L);

        assertThat(snapshot.id()).isEqualTo(1L);
        assertThat(snapshot.price()).isEqualByComparingTo("399.00");
        assertThat(snapshot.status()).isEqualTo("ON_SALE");
        // 快照是下单判定的依据，不能走缓存：缓存里可能是下架前的旧状态
        verify(cacheHelper, never()).get(any(), any());
    }

    @Test
    void should_throw_when_snapshot_target_missing() {
        when(productMapper.selectById(404L)).thenReturn(null);

        assertThatThrownBy(() -> productService.getSnapshot(404L))
                .isInstanceOf(BizException.class)
                .satisfies(ex ->
                        assertThat(((BizException) ex).getCode()).isEqualTo(ErrorCode.PRODUCT_NOT_FOUND.getCode()));
    }

    private static ProductEntity product(Long id, String status) {
        ProductEntity entity = new ProductEntity();
        entity.setId(id);
        entity.setName("机械键盘");
        entity.setCategory("外设");
        entity.setPrice(new BigDecimal("399.00"));
        entity.setDescription("87 键");
        entity.setStatus(status);
        return entity;
    }
}
