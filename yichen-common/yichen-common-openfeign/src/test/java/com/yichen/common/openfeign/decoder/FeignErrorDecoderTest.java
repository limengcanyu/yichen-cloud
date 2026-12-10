package com.yichen.common.openfeign.decoder;

import static org.assertj.core.api.Assertions.assertThat;

import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import feign.Request;
import feign.Response;
import java.nio.charset.StandardCharsets;
import java.util.Map;
import org.junit.jupiter.api.Test;
import tools.jackson.databind.json.JsonMapper;

/**
 * 错误解码契约：下游的业务码必须原样带到上游，
 * HTTP 状态只能作为兜底，不能把"库存不足 3001"降级成"参数不合法 400"。
 */
class FeignErrorDecoderTest {

    private final FeignErrorDecoder decoder =
            new FeignErrorDecoder(JsonMapper.builder().build());

    @Test
    void should_keep_business_code_from_body() {
        BizException ex = (BizException) decoder.decode(
                "InventoryClient#deduct", response(409, "{\"code\":3001,\"message\":\"商品 1003 库存不足，剩余 7\"}"));

        assertThat(ex.getCode()).isEqualTo(ErrorCode.INVENTORY_NOT_ENOUGH.getCode());
        assertThat(ex.getMessage()).isEqualTo("商品 1003 库存不足，剩余 7");
    }

    @Test
    void should_keep_not_found_code_from_body() {
        BizException ex = (BizException)
                decoder.decode("ProductClient#getProduct", response(404, "{\"code\":2001,\"message\":\"商品不存在\"}"));

        assertThat(ex.getCode()).isEqualTo(ErrorCode.PRODUCT_NOT_FOUND.getCode());
    }

    @Test
    void should_fallback_to_status_when_body_empty() {
        BizException ex = (BizException) decoder.decode("UserClient#authenticate", response(401, ""));

        assertThat(ex.getCode()).isEqualTo(ErrorCode.UNAUTHORIZED.getCode());
        assertThat(ex.getMessage()).isEqualTo(ErrorCode.UNAUTHORIZED.getMessage());
    }

    @Test
    void should_map_server_error_to_remote_failed() {
        BizException ex = (BizException) decoder.decode("PaymentClient#create", response(500, "boom"));

        assertThat(ex.getCode()).isEqualTo(ErrorCode.REMOTE_CALL_FAILED.getCode());
    }

    private Response response(int status, String body) {
        Request request =
                Request.create(Request.HttpMethod.POST, "/internal/test", Map.of(), null, StandardCharsets.UTF_8, null);
        return Response.builder()
                .status(status)
                .reason("test")
                .request(request)
                .headers(Map.of("content-type", java.util.List.of("application/json")))
                .body(body, StandardCharsets.UTF_8)
                .build();
    }
}
