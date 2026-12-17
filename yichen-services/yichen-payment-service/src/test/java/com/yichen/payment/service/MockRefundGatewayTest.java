package com.yichen.payment.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.math.BigDecimal;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.Test;
import org.springframework.mock.env.MockEnvironment;

/**
 * 模拟退款渠道的账本语义：受理即入账，慢返回被打断也不影响账本。
 *
 * <p>这条顺序是退款自动查单能不能被验证到的前提：如果先 sleep 后记账，
 * 超时打断时账本是空的，"渠道退成功但我们判成 UNKNOWN"这个现实场景根本造不出来。
 */
class MockRefundGatewayTest {

    private MockRefundGateway gateway(long delayMillis, int failTimes) {
        MockEnvironment environment = new MockEnvironment();
        environment.setProperty("yichen.refund.mock-delay-millis", Long.toString(delayMillis));
        environment.setProperty("yichen.refund.mock-fail-times", Integer.toString(failTimes));
        return new MockRefundGateway(environment);
    }

    @Test
    void should_record_trade_so_it_can_be_queried_later() {
        MockRefundGateway gateway = gateway(0L, 0);

        gateway.refund("REF-1", "PAY-1", new BigDecimal("399.00"));

        assertThat(gateway.queryRefund("REF-1")).hasValueSatisfying(trade -> {
            assertThat(trade.success()).isTrue();
            assertThat(trade.amount()).isEqualByComparingTo("399.00");
            assertThat(trade.tradeNo()).startsWith("MOCKR");
        });
    }

    @Test
    void should_not_record_trade_when_channel_rejects() {
        MockRefundGateway gateway = gateway(0L, 1);

        assertThatThrownBy(() -> gateway.refund("REF-2", "PAY-2", new BigDecimal("1.00")))
                .isInstanceOf(IllegalStateException.class)
                .hasMessageContaining("模拟渠道退款失败");

        // 渠道拒绝 = 钱没动，账本里不能有这笔，否则查单会把"没退"当"退成功"
        assertThat(gateway.queryRefund("REF-2")).isEmpty();

        gateway.refund("REF-3", "PAY-3", new BigDecimal("1.00"));
        assertThat(gateway.queryRefund("REF-3")).isPresent();
    }

    @Test
    void should_already_have_trade_recorded_while_response_is_still_hanging() throws Exception {
        MockRefundGateway gateway = gateway(5_000L, 0);
        AtomicReference<RuntimeException> thrown = new AtomicReference<>();

        Thread caller = new Thread(
                () -> {
                    try {
                        gateway.refund("REF-SLOW", "PAY-SLOW", new BigDecimal("399.00"));
                    } catch (RuntimeException ex) {
                        thrown.set(ex);
                    }
                },
                "slow-refund-caller");
        caller.start();
        try {
            long deadline = System.currentTimeMillis() + 3_000;
            while (gateway.find("REF-SLOW").isEmpty() && System.currentTimeMillis() < deadline) {
                Thread.sleep(20);
            }
            // 调用方还没拿到返回，渠道侧账本已经有了——这才是现实里的"钱退了，我们没听到"
            assertThat(gateway.queryRefund("REF-SLOW")).isPresent();

            caller.interrupt();
            caller.join(5_000);
        } finally {
            caller.interrupt();
        }

        assertThat(thrown.get()).isInstanceOf(IllegalStateException.class);
        // 被打断只代表这次没拿到回音，账本不受影响
        assertThat(gateway.queryRefund("REF-SLOW")).isPresent();
    }

    @Test
    void should_seed_explicit_failure_for_verification_scripts() {
        MockRefundGateway gateway = gateway(0L, 0);

        gateway.seed("REF-4", new BigDecimal("2.00"), false);

        assertThat(gateway.queryRefund("REF-4"))
                .hasValueSatisfying(trade -> assertThat(trade.success()).isFalse());
        assertThat(gateway.tradeCount()).isEqualTo(1);
    }
}
