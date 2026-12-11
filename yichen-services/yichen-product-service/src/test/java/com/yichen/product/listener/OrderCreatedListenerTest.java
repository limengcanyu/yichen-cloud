package com.yichen.product.listener;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.event.OrderCreatedPayload;
import com.yichen.api.event.OrderItemPayload;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.mq.codec.EventEnvelopeCodec;
import com.yichen.common.mq.event.EventEnvelope;
import com.yichen.product.mapper.ProductMapper;
import java.math.BigDecimal;
import java.time.Duration;
import java.time.Instant;
import java.util.List;
import org.junit.jupiter.api.Test;

/**
 * 订单创建事件累加销量：同一事件不能加两次，商品不存在不能把消息堵在分区里。
 */
class OrderCreatedListenerTest {

    private final EventEnvelopeCodec codec = mock(EventEnvelopeCodec.class);
    private final RedisCacheHelper cacheHelper = mock(RedisCacheHelper.class);
    private final ProductMapper productMapper = mock(ProductMapper.class);
    private final OrderCreatedListener listener = new OrderCreatedListener(codec, cacheHelper, productMapper);

    @Test
    void should_add_quantity_of_each_item() {
        EventEnvelope envelope = envelope("EV1");
        when(codec.decode("msg")).thenReturn(envelope);
        when(codec.payload(envelope, OrderCreatedPayload.class))
                .thenReturn(new OrderCreatedPayload(
                        "OD1", 1L, new BigDecimal("798.00"), List.of(item(1001L, 1), item(1002L, 2))));
        when(cacheHelper.exists(anyString())).thenReturn(false);
        when(productMapper.incrementSales(any(), anyInt())).thenReturn(1);

        listener.onMessage("msg");

        verify(productMapper).incrementSales(1001L, 1);
        verify(productMapper).incrementSales(1002L, 2);
        verify(cacheHelper).markIfAbsent(anyString(), any(Duration.class));
    }

    /** 重复投递：Redis 里已有消费标记，不能再加一次，否则销量虚高且无法回滚。 */
    @Test
    void should_skip_when_event_already_consumed() {
        when(codec.decode("msg")).thenReturn(envelope("EV2"));
        when(cacheHelper.exists(anyString())).thenReturn(true);

        listener.onMessage("msg");

        verify(productMapper, never()).incrementSales(any(), anyInt());
        verify(cacheHelper, never()).markIfAbsent(anyString(), any(Duration.class));
    }

    /**
     * 商品已被删除或从未同步过来时，{@code incrementSales} 影响 0 行。
     * 这是"这条消息对当前库没意义"，不是故障——必须照常标记已消费，否则会一直重投占住分区。
     */
    @Test
    void should_mark_consumed_even_when_product_missing() {
        EventEnvelope envelope = envelope("EV3");
        when(codec.decode("msg")).thenReturn(envelope);
        when(codec.payload(envelope, OrderCreatedPayload.class))
                .thenReturn(new OrderCreatedPayload("OD2", 1L, BigDecimal.TEN, List.of(item(9999L, 3))));
        when(cacheHelper.exists(anyString())).thenReturn(false);
        when(productMapper.incrementSales(eq(9999L), eq(3))).thenReturn(0);

        listener.onMessage("msg");

        verify(cacheHelper, times(1)).markIfAbsent(anyString(), any(Duration.class));
    }

    private EventEnvelope envelope(String eventId) {
        return new EventEnvelope(eventId, "ORDER_CREATED", "OD1", Instant.now(), null);
    }

    private OrderItemPayload item(Long productId, int quantity) {
        return new OrderItemPayload(productId, "商品" + productId, quantity, new BigDecimal("399.00"));
    }
}
