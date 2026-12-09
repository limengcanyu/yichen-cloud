package com.yichen.api.dto;

import java.util.List;

/**
 * 认证服务向用户服务换取的身份信息。不含密码散列，凭证校验在下游完成。
 */
public record UserAuthDTO(Long userId, String username, String nickname, List<String> roles, boolean enabled) {
}