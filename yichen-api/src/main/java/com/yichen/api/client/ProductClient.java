package com.yichen.api.client;

import com.yichen.api.dto.ProductDTO;
import com.yichen.common.core.api.Result;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;

@FeignClient(
        name = "yichen-product-service",
        path = "/internal/products",
        contextId = "productClient",
        fallbackFactory = ProductClientFallbackFactory.class)
public interface ProductClient {

    @GetMapping("/{id}")
    Result<ProductDTO> getProduct(@PathVariable("id") Long id);
}
