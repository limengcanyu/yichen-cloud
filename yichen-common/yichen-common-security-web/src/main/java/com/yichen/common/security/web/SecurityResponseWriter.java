package com.yichen.common.security.web;

import com.yichen.common.core.constant.CommonConstants;
import com.yichen.common.core.enums.ErrorCode;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import org.slf4j.MDC;

/**
 * 安全拦截阶段（还没进入 Controller）也要返回与业务一致的 JSON 结构，
 * 否则前端会拿到 Spring Security 默认的空 401/403 页面，无法区分错误类型。
 */
final class SecurityResponseWriter {

    private SecurityResponseWriter() {}

    static void write(HttpServletResponse response, int httpStatus, ErrorCode errorCode, String message)
            throws IOException {
        response.setStatus(httpStatus);
        response.setCharacterEncoding(StandardCharsets.UTF_8.name());
        response.setContentType("application/json;charset=UTF-8");
        String traceId = MDC.get(CommonConstants.MDC_TRACE_ID);
        String body = """
                {"code":%d,"message":"%s","data":null,"traceId":%s,"timestamp":%d}"""
                .formatted(
                        errorCode.getCode(),
                        escape(message),
                        traceId == null ? "null" : "\"" + escape(traceId) + "\"",
                        System.currentTimeMillis());
        response.getWriter().write(body);
    }

    private static String escape(String raw) {
        if (raw == null) {
            return "";
        }
        return raw.replace("\\", "\\\\").replace("\"", "\\\"");
    }
}
