package com.yichen.common.openfeign.interceptor;

import com.yichen.common.core.constant.CommonConstants;
import feign.RequestInterceptor;
import feign.RequestTemplate;
import org.slf4j.MDC;
import org.springframework.security.core.Authentication;
import org.springframework.security.core.context.SecurityContextHolder;
import org.springframework.security.oauth2.server.resource.authentication.JwtAuthenticationToken;

/**
 * 服务间调用上下文透传：
 * 1. 用户令牌（若当前请求是用户态）原样传递，下游继续做鉴权与审计；
 * 2. X-Internal-Key 用于放行下游 /internal/** 接口；
 * 3. X-Trace-Id 补齐非 tracing 场景的链路串联。
 */
public class FeignRequestInterceptor implements RequestInterceptor {

    private final String internalKey;

    public FeignRequestInterceptor(String internalKey) {
        this.internalKey = internalKey;
    }

    @Override
    public void apply(RequestTemplate template) {
        if (internalKey != null && !internalKey.isBlank()) {
            template.header(CommonConstants.HEADER_INTERNAL_KEY, internalKey);
        }
        String traceId = MDC.get(CommonConstants.MDC_TRACE_ID);
        if (traceId != null && !traceId.isBlank()) {
            template.header(CommonConstants.HEADER_TRACE_ID, traceId);
        }
        Authentication authentication = SecurityContextHolder.getContext().getAuthentication();
        if (authentication instanceof JwtAuthenticationToken jwtAuthentication) {
            template.header(
                    "Authorization",
                    CommonConstants.BEARER_PREFIX + jwtAuthentication.getToken().getTokenValue());
        }
    }
}
