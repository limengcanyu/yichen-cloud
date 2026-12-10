package com.yichen.api.client;

import com.yichen.api.dto.RefundCreateRequest;
import com.yichen.api.dto.RefundInfoDTO;
import com.yichen.common.core.api.Result;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;

@FeignClient(
        name = "yichen-payment-service",
        path = "/internal/refunds",
        contextId = "refundClient",
        fallbackFactory = RefundClientFallbackFactory.class)
public interface RefundClient {

    /** 建退款单（按订单号幂等）：订单已关闭但收到支付成功时调用 */
    @PostMapping
    Result<RefundInfoDTO> create(@RequestBody RefundCreateRequest request);

    @GetMapping("/by-order/{orderNo}")
    Result<RefundInfoDTO> getByOrderNo(@PathVariable("orderNo") String orderNo);
}
