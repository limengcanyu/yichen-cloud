package com.yichen.user.controller;

import com.yichen.common.core.api.PageQuery;
import com.yichen.common.core.api.PageResult;
import com.yichen.common.core.api.Result;
import com.yichen.user.dto.RegisterRequest;
import com.yichen.user.dto.UpdateUserRequest;
import com.yichen.user.dto.UserResponse;
import com.yichen.user.service.UserService;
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

@Tag(name = "用户", description = "注册、查询、资料维护")
@RestController
@RequestMapping("/users")
public class UserController {

    private final UserService userService;

    public UserController(UserService userService) {
        this.userService = userService;
    }

    @Operation(summary = "注册")
    @PostMapping("/register")
    public Result<Long> register(@Valid @RequestBody RegisterRequest request) {
        return Result.ok(userService.register(request));
    }

    @Operation(summary = "按 ID 查询用户")
    @GetMapping("/{id}")
    public Result<UserResponse> getById(@PathVariable("id") Long id) {
        return Result.ok(userService.getById(id));
    }

    @Operation(summary = "分页查询用户（仅管理员）")
    @PreAuthorize("hasRole('ADMIN')")
    @GetMapping
    public Result<PageResult<UserResponse>> page(@RequestParam(defaultValue = "1") Integer pageNum,
                                                 @RequestParam(defaultValue = "10") Integer pageSize) {
        return Result.ok(userService.page(PageQuery.of(pageNum, pageSize)));
    }

    @Operation(summary = "修改资料")
    @PutMapping("/{id}")
    public Result<Void> update(@PathVariable("id") Long id, @Valid @RequestBody UpdateUserRequest request) {
        userService.update(id, request);
        return Result.ok();
    }
}