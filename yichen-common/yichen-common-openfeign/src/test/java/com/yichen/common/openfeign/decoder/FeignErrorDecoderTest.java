package com.yichen.common.openfeign.decoder;

import static org.assertj.core.api.Assertions.assertThat;

import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.core.exception.DownstreamException;
import feign.Request;
import feign.Response;
import java.nio.charset.StandardCharsets;
import java.util.Map;
import org.junit.jupiter.api.Test;
import tools.jackson.databind.json.JsonMapper;

/**
 * 错误解码契约：下游的业务码必须原样带到上游，
 * HTTP 状态只能作为兜底，不能把"库存不足 3001"降级成"参数不合法 400"。
 *
 * <p>同时还决定了异常类型：带业务码的抛 BizException（不计入熔断失败率），
 * 没有业务码的抛 DownstreamException（计入）。这条边界是抢购场景下不被熔断的关键。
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
    void should_treat_4xx_without_body_as_business() {
        // 实测这个 Feign 版本在 4xx 时 body 是 null，读不到下游的业务码。
        // 此时必须按状态判成业务错误：登录密码错的 401 若被当成"下游故障"，
        // auth 侧会返回"服务暂时不可用"，用户看到的是系统故障而不是密码错
        BizException ex = (BizException) decoder.decode("UserClient#authenticate", response(401, ""));

        assertThat(ex.getCode()).isEqualTo(ErrorCode.UNAUTHORIZED.getCode());
        assertThat(ex.getMessage()).isEqualTo(ErrorCode.UNAUTHORIZED.getMessage());
    }

    @Test
    void should_map_server_error_to_remote_failed() {
        DownstreamException ex = (DownstreamException) decoder.decode("PaymentClient#create", response(500, "boom"));

        assertThat(ex.getCode()).isEqualTo(ErrorCode.REMOTE_CALL_FAILED.getCode());
    }

    @Test
    void should_not_classify_business_code_as_downstream_failure() {
        // 这条边界错了就会连锁出错：BizException 被算进熔断失败率 -> 熔断打开 ->
        // 抢购时 15 个"库存不足"把库存接口熔断 -> 后续请求全变 503
        Exception ex = decoder.decode("InventoryClient#deduct", response(409, "{\"code\":3001,\"message\":\"库存不足\"}"));

        assertThat(ex).isInstanceOf(BizException.class).isNotInstanceOf(DownstreamException.class);
    }

    @Test
    void should_classify_5xx_without_business_code_as_downstream() {
        DownstreamException ex = (DownstreamException)
                decoder.decode("InventoryClient#deduct", response(503, "{\"code\":503,\"message\":\"服务暂时不可用\"}"));

        assertThat(ex.getCode()).isEqualTo(ErrorCode.SERVICE_UNAVAILABLE.getCode());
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
