package com.yichen.inventory.controller;

import com.yichen.common.core.api.Result;
import com.yichen.inventory.dto.InventoryResponse;
import com.yichen.inventory.service.InventoryService;
import io.swagger.v3.oas.annotations.Operation;
import io.swagger.v3.oas.annotations.tags.Tag;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@Tag(name = "库存", description = "库存查询")
@RestController
@RequestMapping("/inventory")
public class InventoryController {

    private final InventoryService inventoryService;

    public InventoryController(InventoryService inventoryService) {
        this.inventoryService = inventoryService;
    }

    @Operation(summary = "查询商品库存")
    @GetMapping("/{productId}")
    public Result<InventoryResponse> query(@PathVariable("productId") Long productId) {
        return Result.ok(inventoryService.getByProductId(productId));
    }
}
