package com.yichen.common.openfeign.decoder;

import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import feign.Response;
import feign.Util;
import feign.codec.ErrorDecoder;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import tools.jackson.databind.ObjectMapper;

import java.nio.charset.StandardCharsets;
import java.util.Map;

/**
 * 把下游的 HTTP 错误翻译成本地业务异常：
 * 优先保留响应体里的业务码（库存不足 3001 这类不能降级成 400，否则前端分支就断了），
 * 响应体没有 code 时才按 HTTP 状态兜底。
 */
public class FeignErrorDecoder implements ErrorDecoder {

    private static final Logger log = LoggerFactory.getLogger(FeignErrorDecoder.class);

    private final ObjectMapper objectMapper;

    public FeignErrorDecoder(ObjectMapper objectMapper) {
        this.objectMapper = objectMapper;
    }

    @Override
    public Exception decode(String methodKey, Response response) {
        String body = readBody(response);
        log.warn("下游调用失败 method={} status={} body={}", methodKey, response.status(), body);

        Map<?, ?> payload = parse(body);
        int bodyCode = codeOf(payload);
        int code = bodyCode > 0 ? bodyCode : mapStatus(response.status());
        return new BizException(code, messageOf(payload, code));
    }

    private int codeOf(Map<?, ?> payload) {
        Object code = payload.get("code");
        if (code instanceof Number number) {
            return number.intValue();
        }
        if (code != null) {
            try {
                return Integer.parseInt(String.valueOf(code));
            } catch (NumberFormatException ignored) {
                return 0;
            }
        }
        return 0;
    }

    /** 响应体里没有 message 时（例如 401 的下游响应体为空），用错误码自带的文案兜底 */
    private String messageOf(Map<?, ?> payload, int code) {
        Object message = payload.get("message");
        if (message != null && !String.valueOf(message).isBlank()) {
            return String.valueOf(message);
        }
        for (ErrorCode errorCode : ErrorCode.values()) {
            if (errorCode.getCode() == code) {
                return errorCode.getMessage();
            }
        }
        return ErrorCode.REMOTE_CALL_FAILED.getMessage();
    }

    private int mapStatus(int status) {
        return switch (status) {
            case 401 -> ErrorCode.UNAUTHORIZED.getCode();
            case 403 -> ErrorCode.FORBIDDEN.getCode();
            case 404 -> ErrorCode.NOT_FOUND.getCode();
            case 429 -> ErrorCode.TOO_MANY_REQUESTS.getCode();
            default -> status >= 500 ? ErrorCode.REMOTE_CALL_FAILED.getCode() : ErrorCode.BAD_REQUEST.getCode();
        };
    }

    private Map<?, ?> parse(String body) {
        if (body == null || body.isBlank()) {
            return Map.of();
        }
        try {
            return objectMapper.readValue(body, Map.class);
        } catch (Exception ex) {
            return Map.of();
        }
    }

    private String readBody(Response response) {
        if (response.body() == null) {
            return "";
        }
        try {
            return Util.toString(response.body().asReader(StandardCharsets.UTF_8));
        } catch (Exception ex) {
            return "";
        }
    }
}