package com.yichen.user.controller;

import com.yichen.api.dto.UserAuthDTO;
import com.yichen.api.dto.UserAuthRequest;
import com.yichen.common.core.api.Result;
import com.yichen.user.service.UserService;
import io.swagger.v3.oas.annotations.Hidden;
import jakarta.validation.Valid;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

/**
 * 内部接口，仅供认证服务调用。由 InternalApiKeyFilter 校验 X-Internal-Key，
 * 网关不会把 /internal/** 暴露出去。
 */
@Hidden
@RestController
@RequestMapping("/internal/users")
public class InternalUserController {

    private final UserService userService;

    public InternalUserController(UserService userService) {
        this.userService = userService;
    }

    @PostMapping("/authenticate")
    public Result<UserAuthDTO> authenticate(@Valid @RequestBody UserAuthRequest request) {
        return Result.ok(userService.authenticate(request.username(), request.password()));
    }
}
