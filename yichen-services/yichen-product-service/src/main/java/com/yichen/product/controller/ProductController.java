package com.yichen.product.controller;

import com.yichen.common.core.api.PageQuery;
import com.yichen.common.core.api.PageResult;
import com.yichen.common.core.api.Result;
import com.yichen.product.dto.ProductCreateRequest;
import com.yichen.product.dto.ProductResponse;
import com.yichen.product.service.ProductService;
import io.swagger.v3.oas.annotations.Operation;
import io.swagger.v3.oas.annotations.tags.Tag;
import jakarta.validation.Valid;
import org.springframework.security.access.prepost.PreAuthorize;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

@Tag(name = "商品", description = "商品目录查询与维护")
@RestController
@RequestMapping("/products")
public class ProductController {

    private final ProductService productService;

    public ProductController(ProductService productService) {
        this.productService = productService;
    }

    @Operation(summary = "分页查询商品")
    @GetMapping
    public Result<PageResult<ProductResponse>> page(@RequestParam(defaultValue = "1") Integer pageNum,
                                                    @RequestParam(defaultValue = "10") Integer pageSize,
                                                    @RequestParam(required = false) String keyword) {
        return Result.ok(productService.page(PageQuery.of(pageNum, pageSize), keyword));
    }

    @Operation(summary = "商品详情")
    @GetMapping("/{id}")
    public Result<ProductResponse> detail(@PathVariable("id") Long id) {
        return Result.ok(productService.getById(id));
    }

    @Operation(summary = "创建商品（仅管理员）")
    @PreAuthorize("hasRole('ADMIN')")
    @PostMapping
    public Result<Long> create(@Valid @RequestBody ProductCreateRequest request) {
        return Result.ok(productService.create(request));
    }

    @Operation(summary = "上下架（仅管理员）")
    @PreAuthorize("hasRole('ADMIN')")
    @PutMapping("/{id}/status")
    public Result<Void> changeStatus(@PathVariable("id") Long id, @RequestParam("status") String status) {
        productService.changeStatus(id, status);
        return Result.ok();
    }
}