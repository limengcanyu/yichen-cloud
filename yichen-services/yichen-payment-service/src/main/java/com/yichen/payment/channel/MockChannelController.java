package com.yichen.payment.channel;

import com.yichen.common.core.api.Result;
import com.yichen.payment.service.MockRefundGateway;
import com.yichen.payment.service.RefundTrade;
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

    /** 退款侧的账本和支付侧不是一回事，但同样是"渠道侧记录"，放一个入口便于脚本造场景 */
    private final MockRefundGateway refundGateway;

    public MockChannelController(MockChannelQueryGateway gateway, MockRefundGateway refundGateway) {
        this.gateway = gateway;
        this.refundGateway = refundGateway;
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

    /**
     * 渠道侧落一笔退款结论。真实项目由渠道自己产生，这里只能由脚本注入：
     * 想验证"退款自动查单能不能定性"，得先让渠道那边有话说。
     */
    @PostMapping("/refund-trades/{refundNo}")
    public Result<RefundTrade> seedRefund(
            @PathVariable("refundNo") String refundNo,
            @RequestParam("amount") BigDecimal amount,
            @RequestParam(value = "success", defaultValue = "true") boolean success) {
        return Result.ok(refundGateway.seed(refundNo, amount, success));
    }

    @GetMapping("/refund-trades/{refundNo}")
    public Result<RefundTrade> findRefund(@PathVariable("refundNo") String refundNo) {
        return Result.ok(refundGateway.find(refundNo).orElse(null));
    }

    @GetMapping("/refund-trades/count")
    public Result<Integer> refundTradeCount() {
        return Result.ok(refundGateway.tradeCount());
    }
}
