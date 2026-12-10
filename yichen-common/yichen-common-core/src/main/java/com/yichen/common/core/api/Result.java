package com.yichen.common.core.api;

import com.yichen.common.core.constant.CommonConstants;
import com.yichen.common.core.enums.ErrorCode;
import org.slf4j.MDC;

/**
 * 统一响应体。所有对外接口（网关透传、内部接口）都以该结构返回，
 * 前端/调用方只需解析一次 code 与 message。
 */
public record Result<T>(int code, String message, T data, String traceId, long timestamp) {

    public static <T> Result<T> ok(T data) {
        return new Result<>(
                ErrorCode.SUCCESS.getCode(),
                ErrorCode.SUCCESS.getMessage(),
                data,
                currentTraceId(),
                System.currentTimeMillis());
    }

    public static Result<Void> ok() {
        return ok(null);
    }

    public static <T> Result<T> fail(ErrorCode errorCode) {
        return fail(errorCode.getCode(), errorCode.getMessage());
    }

    public static <T> Result<T> fail(ErrorCode errorCode, String message) {
        return fail(errorCode.getCode(), message);
    }

    public static <T> Result<T> fail(int code, String message) {
        return new Result<>(code, message, null, currentTraceId(), System.currentTimeMillis());
    }

    public boolean isSuccess() {
        return code == ErrorCode.SUCCESS.getCode();
    }

    private static String currentTraceId() {
        return MDC.get(CommonConstants.MDC_TRACE_ID);
    }
}
