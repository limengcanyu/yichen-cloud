package com.yichen.common.web.exception;

import com.yichen.common.core.api.Result;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.core.exception.DownstreamException;
import jakarta.validation.ConstraintViolationException;
import java.util.stream.Collectors;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.http.converter.HttpMessageNotReadableException;
import org.springframework.security.access.AccessDeniedException;
import org.springframework.validation.FieldError;
import org.springframework.web.bind.MethodArgumentNotValidException;
import org.springframework.web.bind.MissingServletRequestParameterException;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.RestControllerAdvice;
import org.springframework.web.method.annotation.MethodArgumentTypeMismatchException;
import org.springframework.web.servlet.NoHandlerFoundException;
import org.springframework.web.servlet.resource.NoResourceFoundException;

/**
 * 全局异常出口。约定：
 * - 响应体始终是 {@code Result}（含 code/message/traceId），前端按 code 分支；
 * - HTTP 状态码与 code 语义保持一致（401/403/404/409/500 等），
 *   否则网关、Prometheus、告警都只看到 200，会把失败当成功统计。
 */
@RestControllerAdvice
public class GlobalExceptionHandler {

    private static final Logger log = LoggerFactory.getLogger(GlobalExceptionHandler.class);

    @ExceptionHandler(BizException.class)
    public ResponseEntity<Result<Void>> handleBizException(BizException ex) {
        log.warn("业务异常 code={} message={}", ex.getCode(), ex.getMessage());
        return build(HttpStatus.valueOf(resolveStatus(ex.getCode())), Result.fail(ex.getCode(), ex.getMessage()));
    }

    /**
     * 下游基础设施故障。不暴露内网细节，统一成可重试的友好提示；
     * 响应体里的 code 仍是原始的 5xx / 401，方便前端区分"对方挂了"和"鉴权失败"。
     */
    @ExceptionHandler(DownstreamException.class)
    public ResponseEntity<Result<Void>> handleDownstreamException(DownstreamException ex) {
        log.error("下游服务异常 code={} message={}", ex.getCode(), ex.getMessage());
        return build(
                HttpStatus.valueOf(resolveStatus(ex.getCode())),
                Result.fail(ex.getCode(), ErrorCode.SERVICE_UNAVAILABLE.getMessage()));
    }

    @ExceptionHandler(MethodArgumentNotValidException.class)
    public ResponseEntity<Result<Void>> handleMethodArgumentNotValid(MethodArgumentNotValidException ex) {
        String message = ex.getBindingResult().getFieldErrors().stream()
                .map(this::formatFieldError)
                .collect(Collectors.joining("; "));
        return build(
                HttpStatus.BAD_REQUEST,
                Result.fail(ErrorCode.BAD_REQUEST, message.isBlank() ? ErrorCode.BAD_REQUEST.getMessage() : message));
    }

    @ExceptionHandler(ConstraintViolationException.class)
    public ResponseEntity<Result<Void>> handleConstraintViolation(ConstraintViolationException ex) {
        String message = ex.getConstraintViolations().stream()
                .map(violation -> violation.getPropertyPath() + " " + violation.getMessage())
                .collect(Collectors.joining("; "));
        return build(HttpStatus.BAD_REQUEST, Result.fail(ErrorCode.BAD_REQUEST, message));
    }

    @ExceptionHandler({
        HttpMessageNotReadableException.class,
        MissingServletRequestParameterException.class,
        MethodArgumentTypeMismatchException.class
    })
    public ResponseEntity<Result<Void>> handleBadRequest(Exception ex) {
        log.warn("请求参数解析失败: {}", ex.getMessage());
        return build(HttpStatus.BAD_REQUEST, Result.fail(ErrorCode.BAD_REQUEST));
    }

    @ExceptionHandler(Exception.class)
    public ResponseEntity<Result<Void>> handleException(Exception ex) {
        // 方法级鉴权失败（@PreAuthorize）在这里会以 AuthorizationDeniedException 抛出，
        // 必须翻译成 403，否则会被兜底成 500 并掩盖真实的权限问题
        if (ex instanceof AccessDeniedException) {
            log.warn("方法级鉴权失败: {}", ex.getMessage());
            return build(HttpStatus.FORBIDDEN, Result.fail(ErrorCode.FORBIDDEN));
        }
        // 路径写错（如 /payments/{no}/pay）会走到这里，必须是 404 而不是 500
        if (ex instanceof NoResourceFoundException || ex instanceof NoHandlerFoundException) {
            log.warn("请求路径不存在: {}", ex.getMessage());
            return build(HttpStatus.NOT_FOUND, Result.fail(ErrorCode.NOT_FOUND, "请求的接口不存在"));
        }
        log.error("未预期异常", ex);
        return build(HttpStatus.INTERNAL_SERVER_ERROR, Result.fail(ErrorCode.INTERNAL_ERROR));
    }

    private ResponseEntity<Result<Void>> build(HttpStatus status, Result<Void> body) {
        return ResponseEntity.status(status).body(body);
    }

    /** 业务码没有对应的 ErrorCode 常量时（如自定义 code），退化成 409，避免误判为成功 */
    private int resolveStatus(int code) {
        if (code >= 400 && code <= 599) {
            return code;
        }
        for (ErrorCode errorCode : ErrorCode.values()) {
            if (errorCode.getCode() == code) {
                return errorCode.getHttpStatus();
            }
        }
        return HttpStatus.CONFLICT.value();
    }

    private String formatFieldError(FieldError fieldError) {
        return fieldError.getField() + " " + fieldError.getDefaultMessage();
    }
}
