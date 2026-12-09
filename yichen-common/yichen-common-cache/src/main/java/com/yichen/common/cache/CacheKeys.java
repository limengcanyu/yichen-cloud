package com.yichen.common.cache;

import com.yichen.common.core.constant.CommonConstants;

/**
 * 缓存键规范：{应用}:{业务}:{标识}。集中定义可以避免不同服务写错前缀导致互相覆盖。
 */
public final class CacheKeys {

    private static final String APP = "yichen";

    private CacheKeys() {
    }

    public static String user(Long userId) {
        return APP + ":user:" + userId;
    }

    public static String product(Long productId) {
        return APP + ":product:" + productId;
    }

    public static String inventory(Long productId) {
        return APP + ":inventory:" + productId;
    }

    public static String refreshToken(String refreshToken) {
        return APP + ":auth:refresh:" + refreshToken;
    }

    /** 登出后吊销的访问令牌：key 为 JWT 的 jti，TTL 为令牌剩余有效期 */
    public static String accessTokenRevoked(String jti) {
        return CommonConstants.REDIS_KEY_ACCESS_TOKEN_REVOKED + jti;
    }

    public static String orderIdempotent(String idempotencyKey) {
        return APP + ":order:idempotent:" + idempotencyKey;
    }

    public static String orderIdempotentResult(String idempotencyKey) {
        return APP + ":order:idempotent:result:" + idempotencyKey;
    }

    public static String mqConsumed(String consumer, String eventId) {
        return APP + ":mq:" + consumer + ":" + eventId;
    }

    /** 支付渠道回调去重：同一渠道的同一 nonce 只接受一次 */
    public static String paymentCallbackNonce(String channel, String nonce) {
        return APP + ":payment:callback-nonce:" + channel + ":" + nonce;
    }

    public static String lock(String businessKey) {
        return APP + ":lock:" + businessKey;
    }
}