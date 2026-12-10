package com.yichen.auth.dto;

/**
 * 令牌响应。expiresIn 单位为秒，前端据此提前刷新，避免请求打到过期令牌。
 */
public record TokenResponse(String accessToken, String refreshToken, String tokenType, long expiresIn) {}
