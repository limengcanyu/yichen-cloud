package com.yichen.order.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.baomidou.mybatisplus.core.MybatisConfiguration;
import com.baomidou.mybatisplus.core.metadata.TableInfoHelper;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.entity.OrderItemEntity;
import com.yichen.order.mapper.OrderItemMapper;
import com.yichen.order.mapper.OrderMapper;
import java.util.List;
import org.apache.ibatis.builder.MapperBuilderAssistant;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;

/**
 * 支付回调落库：条件更新只对"待支付"生效，重复事件不重复推进状态。
 */
class OrderPersistServiceTest {

    private final OrderMapper orderMapper = mock(OrderMapper.class);
    private final OrderItemMapper orderItemMapper = mock(OrderItemMapper.class);
    private final OrderPersistService persistService = new OrderPersistService(orderMapper, orderItemMapper);

    @BeforeAll
    static void initTableInfo() {
        MapperBuilderAssistant assistant = new MapperBuilderAssistant(new MybatisConfiguration(), "");
        TableInfoHelper.initTableInfo(assistant, OrderEntity.class);
        // 批量查明细用的是 LambdaQueryWrapper<OrderItemEntity>，没注册会报 "can not find lambda cache"
        TableInfoHelper.initTableInfo(assistant, OrderItemEntity.class);
    }

    @Test
    void should_mark_paid_when_order_waiting_payment() {
        when(orderMapper.update(any(), any())).thenReturn(1);

        assertThat(persistService.markPaid("OD1", "PAY1")).isTrue();
    }

    @Test
    void should_skip_when_order_already_paid() {
        when(orderMapper.update(any(), any())).thenReturn(0);
        when(orderMapper.selectOne(any())).thenReturn(order("OD1", "PAID"));

        assertThat(persistService.markPaid("OD1", "PAY1")).isFalse();
    }

    @Test
    void should_fail_when_order_not_found() {
        when(orderMapper.update(any(), any())).thenReturn(0);
        when(orderMapper.selectOne(any())).thenReturn(null);

        assertThatThrownBy(() -> persistService.markPaid("OD-404", "PAY1"))
                .isInstanceOf(BizException.class)
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.ORDER_NOT_FOUND.getCode());
    }

    @Test
    void should_group_items_by_order_no_in_one_query() {
        when(orderItemMapper.selectList(any()))
                .thenReturn(List.of(item("OD1", 1001L), item("OD2", 1002L), item("OD1", 1003L)));

        var grouped = persistService.itemsByOrderNos(List.of("OD1", "OD2"));

        assertThat(grouped).containsOnlyKeys("OD1", "OD2");
        // 同一单的多件商品要归到一起，且保持查询返回的顺序
        assertThat(grouped.get("OD1")).extracting(OrderItemEntity::getProductId).containsExactly(1001L, 1003L);
        assertThat(grouped.get("OD2")).hasSize(1);
        verify(orderItemMapper, times(1)).selectList(any());
    }

    @Test
    void should_not_hit_database_when_no_order_no_given() {
        assertThat(persistService.itemsByOrderNos(List.of())).isEmpty();
        assertThat(persistService.itemsByOrderNos(null)).isEmpty();
        verify(orderItemMapper, never()).selectList(any());
    }

    private OrderItemEntity item(String orderNo, Long productId) {
        OrderItemEntity item = new OrderItemEntity();
        item.setOrderNo(orderNo);
        item.setProductId(productId);
        return item;
    }

    private OrderEntity order(String orderNo, String status) {
        OrderEntity order = new OrderEntity();
        order.setOrderNo(orderNo);
        order.setStatus(status);
        return order;
    }
}
