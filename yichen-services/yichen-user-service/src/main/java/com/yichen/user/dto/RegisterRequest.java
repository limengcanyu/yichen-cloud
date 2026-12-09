package com.yichen.user.dto;

import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.Pattern;
import jakarta.validation.constraints.Size;

public record RegisterRequest(@NotBlank(message = "用户名不能为空")
                              @Pattern(regexp = "^[a-zA-Z0-9_]{4,20}$", message = "用户名需为 4-20 位字母、数字或下划线")
                              String username,
                              @NotBlank(message = "密码不能为空")
                              @Size(min = 8, max = 32, message = "密码长度需在 8-32 位之间")
                              String password,
                              @Size(max = 32, message = "昵称最长 32 位") String nickname,
                              @Pattern(regexp = "^$|^1[3-9]\\d{9}$", message = "手机号格式不正确") String phone) {
}