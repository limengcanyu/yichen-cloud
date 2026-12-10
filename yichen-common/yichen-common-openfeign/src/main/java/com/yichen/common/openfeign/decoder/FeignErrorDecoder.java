package com.yichen.common.openfeign.decoder;

import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.core.exception.DownstreamException;
import feign.Response;
import feign.Util;
import feign.codec.ErrorDecoder;
import java.nio.charset.StandardCharsets;
import java.util.Map;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import tools.jackson.databind.ObjectMapper;

/**
 * 把下游的 HTTP 错误翻译成本地异常，并且区分两类，因为它们的消费方不同：
 *
 * <ul>
 *   <li>响应体里带业务码（3001 库存不足这类）：抛 {@link BizException}，属于正常业务结论，
 *       不参与熔断统计，fallback 也原样上抛给前端做分支；</li>
 *   <li>没有业务码，只有 HTTP 状态（5xx、401、403、超时）：抛 {@link DownstreamException}，
 *       计入熔断失败率，fallback 降级成"请稍后重试"。</li>
 * </ul>
 *
 * <p>早期两者都抛 BizException，结果抢购时 15 个"库存不足"把熔断器打成 HALF_OPEN，
 * 后续请求在网关外侧就被拒，全都变成 503。
 */
public class FeignErrorDecoder implements ErrorDecoder {

    private static final Logger log = LoggerFactory.getLogger(FeignErrorDecoder.class);

    /** 与 BizExceptions 保持一致：1000 起是业务码，不该被当成"下游故障" */
    private static final int BUSINESS_CODE_START = 1000;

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
        String message = messageOf(payload, code);
        // 分类只看"这个错误能不能靠重试解决"，不看异常长什么样：
        //   业务码（>=1000）与 4xx 都是调用方需要分支处理的结论，不该让熔断器记成故障；
        //   5xx 说明对方真的有问题，计入失败率。
        // 不能只看 body 里的码——实测这个 Feign 版本在 4xx 时 response.body() 是 null，
        // 401 的 body 根本读不到，只能按状态兜底。
        return isBusinessLike(code) ? new BizException(code, message) : new DownstreamException(code, message);
    }

    /** 业务结论：专属业务码，或调用方需要据以分支的 4xx */
    private boolean isBusinessLike(int code) {
        return code >= BUSINESS_CODE_START || (code >= 400 && code < 500);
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
