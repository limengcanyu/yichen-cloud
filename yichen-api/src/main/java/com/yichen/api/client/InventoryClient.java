package com.yichen.api.client;

import com.yichen.api.dto.InventoryDeductRequest;
import com.yichen.api.dto.InventoryDeductResponse;
import com.yichen.api.dto.InventoryRollbackResponse;
import com.yichen.common.core.api.Result;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;

@FeignClient(
        name = "yichen-inventory-service",
        path = "/internal/inventory",
        contextId = "inventoryClient",
        fallbackFactory = InventoryClientFallbackFactory.class)
public interface InventoryClient {

    @PostMapping("/deduct")
    Result<InventoryDeductResponse> deduct(@RequestBody InventoryDeductRequest request);

    @PostMapping("/rollback")
    Result<InventoryRollbackResponse> rollback(@RequestBody InventoryDeductRequest request);
}
