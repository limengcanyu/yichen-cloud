package com.yichen.payment.channel;

import com.yichen.common.core.api.Result;
import io.swagger.v3.oas.annotations.Hidden;
import java.math.BigDecimal;
import java.util.Map;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

/**
 * 只为演示"渠道侧状态"而存在的内部接口（真实项目没有它）：
 * 调一次等于用户在渠道里付了钱，但**不会**主动把回调推给我们，
 * 用来验证"回调丢失时，主动查单能不能把钱找回来"。
 */
@Hidden
@RestController
@RequestMapping("/internal/mock-channel")
public class MockChannelController {

    private final MockChannelQueryGateway gateway;

    public MockChannelController(MockChannelQueryGateway gateway) {
        this.gateway = gateway;
    }

    @PostMapping("/trades/{paymentNo}")
    public Result<ChannelTradeResult> confirmPaid(
            @PathVariable("paymentNo") String paymentNo, @RequestParam("amount") BigDecimal amount) {
        return Result.ok(gateway.confirmPaid(paymentNo, amount));
    }

    /** 每个支付单被查了几次。用来观察"预算不够时，被跳过的是最新的还是最老的" */
    @GetMapping("/query-counts")
    public Result<Map<String, Integer>> queryCounts() {
        return Result.ok(gateway.queryCounts());
    }

    @PostMapping("/query-counts/reset")
    public Result<String> resetQueryCounts() {
        gateway.resetQueryCounts();
        return Result.ok("ok");
    }

    @GetMapping("/trades/{paymentNo}")
    public Result<ChannelTradeResult> find(@PathVariable("paymentNo") String paymentNo) {
        return Result.ok(gateway.find(paymentNo).orElse(null));
    }
}
