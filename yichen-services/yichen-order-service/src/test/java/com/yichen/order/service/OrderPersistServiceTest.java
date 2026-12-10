package com.yichen.order.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import com.baomidou.mybatisplus.core.MybatisConfiguration;
import com.baomidou.mybatisplus.core.metadata.TableInfoHelper;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.order.entity.OrderEntity;
import com.yichen.order.mapper.OrderItemMapper;
import com.yichen.order.mapper.OrderMapper;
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

    private OrderEntity order(String orderNo, String status) {
        OrderEntity order = new OrderEntity();
        order.setOrderNo(orderNo);
        order.setStatus(status);
        return order;
    }
}
