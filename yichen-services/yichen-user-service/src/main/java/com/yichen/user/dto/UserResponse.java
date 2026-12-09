package com.yichen.user.dto;

import java.util.List;

public record UserResponse(Long id, String username, String nickname, String phone, String email,
                           List<String> roles, Integer status) {
}