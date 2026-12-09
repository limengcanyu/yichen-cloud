package com.yichen.order.controller;

import com.yichen.common.core.api.PageQuery;
import com.yichen.common.core.api.PageResult;
import com.yichen.common.core.api.Result;
import com.yichen.common.core.constant.CommonConstants;
import com.yichen.order.dto.CreateOrderRequest;
import com.yichen.order.dto.OrderResponse;
import com.yichen.order.service.OrderService;
import io.swagger.v3.oas.annotations.Operation;
import io.swagger.v3.oas.annotations.tags.Tag;
import jakarta.validation.Valid;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

@Tag(name = "订单", description = "下单、订单查询")
@RestController
@RequestMapping("/orders")
public class OrderController {

    private final OrderService orderService;

    public OrderController(OrderService orderService) {
        this.orderService = orderService;
    }

    @Operation(summary = "下单（建议携带 X-Idempotency-Key 防重复提交）")
    @PostMapping
    public Result<OrderResponse> create(@Valid @RequestBody CreateOrderRequest request,
                                        @RequestHeader(value = CommonConstants.HEADER_IDEMPOTENCY_KEY,
                                                required = false) String idempotencyKey) {
        return Result.ok(orderService.create(request, idempotencyKey));
    }

    @Operation(summary = "订单详情")
    @GetMapping("/{orderNo}")
    public Result<OrderResponse> detail(@PathVariable("orderNo") String orderNo) {
        return Result.ok(orderService.detail(orderNo));
    }

    @Operation(summary = "取消待支付订单（仅本人或管理员，已支付不可取消）")
    @PostMapping("/{orderNo}/cancel")
    public Result<OrderResponse> cancel(@PathVariable("orderNo") String orderNo) {
        return Result.ok(orderService.cancel(orderNo));
    }

    @Operation(summary = "我的订单")
    @GetMapping
    public Result<PageResult<OrderResponse>> myOrders(@RequestParam(defaultValue = "1") Integer pageNum,
                                                      @RequestParam(defaultValue = "10") Integer pageSize) {
        return Result.ok(orderService.myOrders(PageQuery.of(pageNum, pageSize)));
    }
}