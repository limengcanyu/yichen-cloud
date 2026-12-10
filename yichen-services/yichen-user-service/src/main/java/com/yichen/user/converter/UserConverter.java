package com.yichen.user.converter;

import com.yichen.api.dto.UserAuthDTO;
import com.yichen.user.dto.UserResponse;
import com.yichen.user.entity.UserEntity;
import java.util.Arrays;
import java.util.List;

/**
 * 实体与对外模型的转换，集中处理 roles 的逗号串拆分，避免各处重复。
 */
public final class UserConverter {

    private UserConverter() {}

    public static UserResponse toResponse(UserEntity entity) {
        return new UserResponse(
                entity.getId(),
                entity.getUsername(),
                entity.getNickname(),
                entity.getPhone(),
                entity.getEmail(),
                splitRoles(entity.getRoles()),
                entity.getStatus());
    }

    public static UserAuthDTO toAuthDTO(UserEntity entity) {
        return new UserAuthDTO(
                entity.getId(),
                entity.getUsername(),
                entity.getNickname(),
                splitRoles(entity.getRoles()),
                Integer.valueOf(1).equals(entity.getStatus()));
    }

    public static List<String> splitRoles(String roles) {
        if (roles == null || roles.isBlank()) {
            return List.of();
        }
        return Arrays.stream(roles.split(","))
                .map(String::trim)
                .filter(role -> !role.isEmpty())
                .toList();
    }
}
