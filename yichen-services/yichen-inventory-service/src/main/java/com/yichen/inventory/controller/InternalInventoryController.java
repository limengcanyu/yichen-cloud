package com.yichen.inventory.controller;

import com.yichen.api.dto.InventoryDeductRequest;
import com.yichen.api.dto.InventoryDeductResponse;
import com.yichen.api.dto.InventoryRollbackResponse;
import com.yichen.common.core.api.Result;
import com.yichen.inventory.dto.InventoryFlowResponse;
import com.yichen.inventory.dto.InventoryResponse;
import com.yichen.inventory.dto.ReconcileResult;
import com.yichen.inventory.job.InventoryReconcileJob;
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
    private final InventoryReconcileJob reconcileJob;

    public InternalInventoryController(InventoryService inventoryService, InventoryReconcileJob reconcileJob) {
        this.inventoryService = inventoryService;
        this.reconcileJob = reconcileJob;
    }

    @PostMapping("/deduct")
    public Result<InventoryDeductResponse> deduct(@Valid @RequestBody InventoryDeductRequest request) {
        return Result.ok(inventoryService.deduct(request));
    }

    @PostMapping("/rollback")
    public Result<InventoryRollbackResponse> rollback(@Valid @RequestBody InventoryDeductRequest request) {
        return Result.ok(inventoryService.rollback(request));
    }

    /** 按订单号查库存流水：排查"这单扣了几件、回补过没有" */
    @GetMapping("/logs/{orderNo}")
    public Result<List<InventoryFlowResponse>> flows(@PathVariable("orderNo") String orderNo) {
        return Result.ok(inventoryService.findFlows(orderNo));
    }

    /** 手动触发一轮对账。定时任务 10 分钟一次，排查和验证不想等 */
    @PostMapping("/reconcile")
    public Result<ReconcileResult> reconcile() {
        return Result.ok(reconcileJob.reconcile());
    }

    @GetMapping("/{productId}")
    public Result<InventoryResponse> query(@PathVariable("productId") Long productId) {
        return Result.ok(inventoryService.getByProductId(productId));
    }
}
