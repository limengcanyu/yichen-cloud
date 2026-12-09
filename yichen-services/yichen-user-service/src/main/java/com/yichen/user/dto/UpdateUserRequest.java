package com.yichen.user.dto;

import jakarta.validation.constraints.Size;

public record UpdateUserRequest(@Size(max = 32, message = "昵称最长 32 位") String nickname,
                                @Size(max = 20, message = "手机号最长 20 位") String phone,
                                @Size(max = 64, message = "邮箱最长 64 位") String email) {
}