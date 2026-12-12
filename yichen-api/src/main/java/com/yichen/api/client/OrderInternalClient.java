package com.yichen.api.client;

import com.yichen.api.dto.OrderStatusDTO;
import com.yichen.common.core.api.Result;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;

/**
 * 订单内部接口。目前只有库存对账在用：判断一条 DEDUCT 流水对应的订单是否真的存在。
 *
 * <p>不用 {@code OrderClient} 那种"查完整订单"的形态，是因为对账只关心"在不在"，
 * 返回布尔值能少传一堆字段，也不会因为订单字段变更牵连对账逻辑。
 */
@FeignClient(
        name = "yichen-order-service",
        path = "/internal/orders",
        contextId = "orderInternalClient",
        fallbackFactory = OrderInternalClientFallbackFactory.class)
public interface OrderInternalClient {

    /** true=订单存在；false=不存在（可以回补库存）；查不到时抛异常，调用方必须跳过而不是当成 false */
    @GetMapping("/{orderNo}/exists")
    Result<Boolean> exists(@PathVariable("orderNo") String orderNo);

    /**
     * 订单当前状态。支付服务清理僵尸单用：确认订单确实已经关了，才去关支付单。
     *
     * <p>返回 {@code null} 表示查不到（订单不存在，或订单服务不可用）。
     * 调用方必须区分这两种情况——订单不存在可以清理，服务不可用必须跳过。
     * 所以这里额外用 status 字段承载：订单存在时 status 非空，服务不可用时整个对象为 null。
     */
    @GetMapping("/{orderNo}/status")
    Result<OrderStatusDTO> statusOf(@PathVariable("orderNo") String orderNo);
}
