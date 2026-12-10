package com.yichen.auth.service;

import com.yichen.api.client.UserClient;
import com.yichen.api.dto.UserAuthDTO;
import com.yichen.api.dto.UserAuthRequest;
import com.yichen.auth.dto.CurrentUserResponse;
import com.yichen.auth.dto.TokenResponse;
import com.yichen.common.cache.CacheKeys;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.api.Result;
import com.yichen.common.core.context.LoginUser;
import com.yichen.common.core.context.UserContext;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.security.jwt.JwtTokenService;
import java.time.Duration;
import java.time.Instant;
import java.util.Optional;
import java.util.UUID;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.security.oauth2.jwt.Jwt;
import org.springframework.stereotype.Service;

/**
 * 认证核心流程。
 * 说明：访问令牌无状态（不落库），刷新令牌落地 Redis 以支持登出与轮换。
 */
@Service
public class AuthService {

    private static final Logger log = LoggerFactory.getLogger(AuthService.class);
    private static final String TOKEN_TYPE = "Bearer";

    private final UserClient userClient;
    private final JwtTokenService jwtTokenService;
    private final RedisCacheHelper cacheHelper;

    public AuthService(UserClient userClient, JwtTokenService jwtTokenService, RedisCacheHelper cacheHelper) {
        this.userClient = userClient;
        this.jwtTokenService = jwtTokenService;
        this.cacheHelper = cacheHelper;
    }

    public TokenResponse login(String username, String password) {
        Result<UserAuthDTO> result;
        try {
            result = userClient.authenticate(new UserAuthRequest(username, password));
        } catch (BizException ex) {
            // 下游以错误状态码返回时由 Feign 直接抛出，这里统一收敛成登录语义，
            // 避免把"请求参数不合法/用户不存在"这类内部细节暴露给登录方
            log.warn("用户服务认证失败 code={} message={}", ex.getCode(), ex.getMessage());
            int code = ex.getCode();
            if (code == ErrorCode.USER_DISABLED.getCode() || code == ErrorCode.USER_NOT_FOUND.getCode()) {
                throw ex;
            }
            throw new BizException(ErrorCode.USER_PASSWORD_ERROR);
        }
        if (result == null || !result.isSuccess() || result.data() == null) {
            String message = result == null ? ErrorCode.USER_PASSWORD_ERROR.getMessage() : result.message();
            throw new BizException(ErrorCode.USER_PASSWORD_ERROR, message);
        }
        UserAuthDTO user = result.data();
        if (!user.enabled()) {
            throw new BizException(ErrorCode.USER_DISABLED);
        }
        LoginUser loginUser = new LoginUser(user.userId(), user.username(), user.roles());
        log.info("用户登录成功 userId={}", user.userId());
        return issueToken(loginUser);
    }

    /**
     * 刷新令牌采用"一次一换"：旧刷新令牌立即失效，防止被重放。
     */
    public TokenResponse refresh(String refreshToken) {
        Optional<LoginUser> cached = cacheHelper.get(CacheKeys.refreshToken(refreshToken), LoginUser.class);
        LoginUser loginUser = cached.orElseThrow(() -> new BizException(ErrorCode.UNAUTHORIZED, "刷新令牌无效或已过期，请重新登录"));
        cacheHelper.delete(CacheKeys.refreshToken(refreshToken));
        return issueToken(loginUser);
    }

    public void logout(String refreshToken, String accessToken) {
        if (refreshToken != null && !refreshToken.isBlank()) {
            cacheHelper.delete(CacheKeys.refreshToken(refreshToken));
        }
        revokeAccessToken(accessToken);
        log.info("用户登出 userId={}", UserContext.getUserId());
    }

    /**
     * 访问令牌本身无状态，登出时把 jti 写进 Redis 黑名单，网关据此拒绝旧令牌，
     * TTL 取令牌剩余有效期，到期自动清理，黑名单不会无限增长。
     */
    private void revokeAccessToken(String accessToken) {
        if (accessToken == null || accessToken.isBlank()) {
            return;
        }
        String raw = accessToken.startsWith("Bearer ") ? accessToken.substring(7) : accessToken;
        try {
            Jwt jwt = jwtTokenService.decode(raw);
            Instant expiresAt = jwt.getExpiresAt();
            if (expiresAt == null) {
                return;
            }
            Duration ttl = Duration.between(Instant.now(), expiresAt);
            if (ttl.isNegative() || ttl.isZero()) {
                return;
            }
            cacheHelper.set(CacheKeys.accessTokenRevoked(jwt.getId()), "1", ttl);
        } catch (RuntimeException ex) {
            // 令牌已失效时登出仍应成功
            log.warn("登出时解析访问令牌失败，跳过吊销: {}", ex.getMessage());
        }
    }

    public CurrentUserResponse currentUser() {
        LoginUser loginUser = UserContext.require();
        return new CurrentUserResponse(loginUser.userId(), loginUser.username(), loginUser.roles());
    }

    private TokenResponse issueToken(LoginUser loginUser) {
        String accessToken = jwtTokenService.issueAccessToken(loginUser);
        String refreshToken = UUID.randomUUID().toString().replace("-", "");
        cacheHelper.set(
                CacheKeys.refreshToken(refreshToken),
                loginUser,
                Duration.ofSeconds(jwtTokenService.refreshTokenTtlSeconds()));
        return new TokenResponse(accessToken, refreshToken, TOKEN_TYPE, jwtTokenService.accessTokenTtlSeconds());
    }
}
