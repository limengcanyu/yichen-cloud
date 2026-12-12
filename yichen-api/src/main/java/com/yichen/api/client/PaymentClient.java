package com.yichen.api.client;

import com.yichen.api.dto.PaymentCloseResult;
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

    /**
     * 关单前关闭支付单。放在下单主链路之外，只由超时关单任务调用。
     *
     * <p>先问渠道再看库：渠道已经收了钱就补成 PAID（{@code status=PAID}），
     * 没收到才把支付单置为 CLOSED。这样"关单"和"收款"之间没有空窗，
     * 不会再留下"订单已取消、支付单还 WAIT_PAY"的僵尸单。
     */
    @PostMapping("/by-order/{orderNo}/close")
    Result<PaymentCloseResult> closeByOrderNo(@PathVariable("orderNo") String orderNo);
}
