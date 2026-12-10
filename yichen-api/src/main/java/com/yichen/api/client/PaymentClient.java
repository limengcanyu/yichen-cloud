package com.yichen.api.client;

import com.yichen.api.dto.PaymentCreateRequest;
import com.yichen.api.dto.PaymentCreateResponse;
import com.yichen.api.dto.PaymentInfoDTO;
import com.yichen.common.core.api.Result;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;

@FeignClient(
        name = "yichen-payment-service",
        path = "/internal/payments",
        contextId = "paymentClient",
        fallbackFactory = PaymentClientFallbackFactory.class)
public interface PaymentClient {

    @PostMapping
    Result<PaymentCreateResponse> create(@RequestBody PaymentCreateRequest request);

    /** 对账补偿用：按订单号查支付结果，不参与下单主链路 */
    @GetMapping("/by-order/{orderNo}")
    Result<PaymentInfoDTO> getByOrderNo(@PathVariable("orderNo") String orderNo);
}
