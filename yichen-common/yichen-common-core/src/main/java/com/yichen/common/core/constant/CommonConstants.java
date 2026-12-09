package com.yichen.common.core.constant;

/**
 * 跨服务约定的常量。请求头是服务间传递身份与链路信息的唯一载体，
 * 任何新增头都必须在此登记，避免各服务各写各的。
 */
public final class CommonConstants {

    /** micrometer tracing 写入 MDC 的 key */
    public static final String MDC_TRACE_ID = "traceId";

    public static final String HEADER_TRACE_ID = "X-Trace-Id";
    public static final String HEADER_USER_ID = "X-User-Id";
    public static final String HEADER_USERNAME = "X-Username";
    public static final String HEADER_ROLES = "X-User-Roles";
    /** 内部接口共享密钥，只有服务间调用才携带 */
    public static final String HEADER_INTERNAL_KEY = "X-Internal-Key";
    /** 幂等键 */
    public static final String HEADER_IDEMPOTENCY_KEY = "X-Idempotency-Key";

    public static final String BEARER_PREFIX = "Bearer ";
    public static final String ROLE_PREFIX = "ROLE_";

    /** 访问令牌吊销标记前缀，网关与认证服务必须共用同一个值 */
    public static final String REDIS_KEY_ACCESS_TOKEN_REVOKED = "yichen:auth:revoked:";

    private CommonConstants() {
    }
}