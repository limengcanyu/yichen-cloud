package com.yichen.product.controller;

import com.yichen.api.dto.ProductDTO;
import com.yichen.common.core.api.Result;
import com.yichen.product.service.ProductService;
import io.swagger.v3.oas.annotations.Hidden;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@Hidden
@RestController
@RequestMapping("/internal/products")
public class InternalProductController {

    private final ProductService productService;

    public InternalProductController(ProductService productService) {
        this.productService = productService;
    }

    @GetMapping("/{id}")
    public Result<ProductDTO> snapshot(@PathVariable("id") Long id) {
        return Result.ok(productService.getSnapshot(id));
    }
}
