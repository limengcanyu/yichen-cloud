package com.yichen.common.core.context;

import java.util.List;

/**
 * 登录用户快照。网关解析 JWT 后通过请求头透传，服务内由过滤器还原到 {@link UserContext}。
 */
public record LoginUser(Long userId, String username, List<String> roles) {

    public LoginUser {
        roles = roles == null ? List.of() : List.copyOf(roles);
    }

    public boolean hasRole(String role) {
        return roles.contains(role);
    }

    public boolean isAdmin() {
        return roles.contains("ADMIN");
    }
}
