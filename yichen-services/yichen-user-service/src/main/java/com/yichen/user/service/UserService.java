package com.yichen.user.service;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.baomidou.mybatisplus.extension.plugins.pagination.Page;
import com.yichen.api.dto.UserAuthDTO;
import com.yichen.common.cache.CacheKeys;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.api.PageQuery;
import com.yichen.common.core.api.PageResult;
import com.yichen.common.core.context.LoginUser;
import com.yichen.common.core.context.UserContext;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.data.support.PageConverter;
import com.yichen.user.converter.UserConverter;
import com.yichen.user.dto.RegisterRequest;
import com.yichen.user.dto.UpdateUserRequest;
import com.yichen.user.dto.UserResponse;
import com.yichen.user.entity.UserEntity;
import com.yichen.user.mapper.UserMapper;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

import java.time.Duration;

@Service
public class UserService {

    private static final Logger log = LoggerFactory.getLogger(UserService.class);
    private static final Duration USER_CACHE_TTL = Duration.ofMinutes(10);
    private static final String DEFAULT_ROLE = "USER";

    private final UserMapper userMapper;
    private final PasswordEncoder passwordEncoder;
    private final RedisCacheHelper cacheHelper;

    public UserService(UserMapper userMapper, PasswordEncoder passwordEncoder, RedisCacheHelper cacheHelper) {
        this.userMapper = userMapper;
        this.passwordEncoder = passwordEncoder;
        this.cacheHelper = cacheHelper;
    }

    @Transactional(rollbackFor = Exception.class)
    public Long register(RegisterRequest request) {
        Long exists = userMapper.selectCount(new LambdaQueryWrapper<UserEntity>()
                .eq(UserEntity::getUsername, request.username()));
        if (exists != null && exists > 0) {
            throw new BizException(ErrorCode.USERNAME_EXISTS);
        }
        UserEntity entity = new UserEntity();
        entity.setUsername(request.username());
        entity.setPassword(passwordEncoder.encode(request.password()));
        entity.setNickname(request.nickname() == null || request.nickname().isBlank()
                ? request.username() : request.nickname());
        entity.setPhone(request.phone());
        entity.setRoles(DEFAULT_ROLE);
        entity.setStatus(1);
        userMapper.insert(entity);
        log.info("用户注册成功 userId={} username={}", entity.getId(), entity.getUsername());
        return entity.getId();
    }

    /**
     * 先查缓存再回源。缓存存的是对外 DTO，避免把密码字段带出去。
     */
    public UserResponse getById(Long id) {
        requireSelfOrAdmin(id, "查看");
        return cacheHelper.get(CacheKeys.user(id), UserResponse.class).orElseGet(() -> {
            UserEntity entity = userMapper.selectById(id);
            if (entity == null) {
                throw new BizException(ErrorCode.USER_NOT_FOUND);
            }
            UserResponse response = UserConverter.toResponse(entity);
            cacheHelper.set(CacheKeys.user(id), response, USER_CACHE_TTL);
            return response;
        });
    }

    public PageResult<UserResponse> page(PageQuery query) {
        Page<UserEntity> page = new Page<>(query.pageNum(), query.pageSize());
        Page<UserEntity> result = userMapper.selectPage(page, new LambdaQueryWrapper<UserEntity>()
                .orderByDesc(UserEntity::getId));
        return PageConverter.toPageResult(result, UserConverter::toResponse);
    }

    @Transactional(rollbackFor = Exception.class)
    public void update(Long id, UpdateUserRequest request) {
        requireSelfOrAdmin(id, "修改");
        UserEntity entity = userMapper.selectById(id);
        if (entity == null) {
            throw new BizException(ErrorCode.USER_NOT_FOUND);
        }
        if (request.nickname() != null) {
            entity.setNickname(request.nickname());
        }
        if (request.phone() != null) {
            entity.setPhone(request.phone());
        }
        if (request.email() != null) {
            entity.setEmail(request.email());
        }
        userMapper.updateById(entity);
        cacheHelper.delete(CacheKeys.user(id));
    }

    /**
     * 内部凭证校验。密码散列不出服务边界，只返回认证结果。
     */
    public UserAuthDTO authenticate(String username, String rawPassword) {
        UserEntity entity = userMapper.selectOne(new LambdaQueryWrapper<UserEntity>()
                .eq(UserEntity::getUsername, username));
        if (entity == null || !passwordEncoder.matches(rawPassword, entity.getPassword())) {
            throw new BizException(ErrorCode.USER_PASSWORD_ERROR);
        }
        if (!Integer.valueOf(1).equals(entity.getStatus())) {
            throw new BizException(ErrorCode.USER_DISABLED);
        }
        return UserConverter.toAuthDTO(entity);
    }

    /**
     * 用户资料属于个人数据，普通用户只能查看/修改自己，管理员不受限。
     */
    private void requireSelfOrAdmin(Long targetId, String action) {
        LoginUser current = UserContext.require();
        if (!current.isAdmin() && !targetId.equals(current.userId())) {
            throw new BizException(ErrorCode.FORBIDDEN, "只能" + action + "自己的资料");
        }
    }
}