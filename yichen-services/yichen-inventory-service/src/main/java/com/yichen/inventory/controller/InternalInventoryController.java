package com.yichen.inventory.controller;

import com.yichen.api.dto.InventoryDeductRequest;
import com.yichen.api.dto.InventoryDeductResponse;
import com.yichen.common.core.api.Result;
import com.yichen.inventory.dto.InventoryFlowResponse;
import com.yichen.inventory.dto.InventoryResponse;
import com.yichen.inventory.service.InventoryService;
import io.swagger.v3.oas.annotations.Hidden;
import jakarta.validation.Valid;
import java.util.List;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@Hidden
@RestController
@RequestMapping("/internal/inventory")
public class InternalInventoryController {

    private final InventoryService inventoryService;

    public InternalInventoryController(InventoryService inventoryService) {
        this.inventoryService = inventoryService;
    }

    @PostMapping("/deduct")
    public Result<InventoryDeductResponse> deduct(@Valid @RequestBody InventoryDeductRequest request) {
        return Result.ok(inventoryService.deduct(request));
    }

    @PostMapping("/rollback")
    public Result<Void> rollback(@Valid @RequestBody InventoryDeductRequest request) {
        inventoryService.rollback(request);
        return Result.ok();
    }

    /** 按订单号查库存流水：排查"这单扣了几件、回补过没有" */
    @GetMapping("/logs/{orderNo}")
    public Result<List<InventoryFlowResponse>> flows(@PathVariable("orderNo") String orderNo) {
        return Result.ok(inventoryService.findFlows(orderNo));
    }

    @GetMapping("/{productId}")
    public Result<InventoryResponse> query(@PathVariable("productId") Long productId) {
        return Result.ok(inventoryService.getByProductId(productId));
    }
}
