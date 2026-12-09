package com.yichen.auth.dto;

import java.util.List;

public record CurrentUserResponse(Long userId, String username, List<String> roles) {
}