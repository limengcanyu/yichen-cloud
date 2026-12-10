package com.yichen.common.core.exception;

import com.yichen.common.core.enums.ErrorCode;

/**
 * 业务异常。由全局异常处理器统一翻译成 {@code Result}，
 * 不做堆栈填充，避免高频业务校验产生性能开销。
 */
public class BizException extends RuntimeException {

    private final int code;

    public BizException(ErrorCode errorCode) {
        this(errorCode.getCode(), errorCode.getMessage());
    }

    public BizException(ErrorCode errorCode, String message) {
        this(errorCode.getCode(), message);
    }

    public BizException(int code, String message) {
        super(message, null, false, false);
        this.code = code;
    }

    public int getCode() {
        return code;
    }

    public static BizException of(ErrorCode errorCode) {
        return new BizException(errorCode);
    }

    public static BizException of(ErrorCode errorCode, String message) {
        return new BizException(errorCode, message);
    }
}
