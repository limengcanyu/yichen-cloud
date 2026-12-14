package com.yichen.order.support;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import org.junit.jupiter.api.Test;
import org.springframework.core.env.Environment;

/**
 * 预算的三个行为：默认值兜底、配置解析、到点中止并计数。
 *
 * <p>重点在"配置写错也不能让下单全挂"——Nacos 上打错一个字就全站 503 是不可接受的。
 */
class OrderCreateBudgetTest {

    private final Environment environment = mock(Environment.class);
    private final SimpleMeterRegistry registry = new SimpleMeterRegistry();
    private final OrderCreateBudget budget = new OrderCreateBudget(environment, registry);

    @Test
    void should_default_to_ten_seconds_when_property_missing() {
        when(environment.getProperty(OrderCreateBudget.PROPERTY)).thenReturn(null);

        assertThat(budget.budgetMillis()).isEqualTo(10_000L);
    }

    @Test
    void should_parse_duration_style_value() {
        when(environment.getProperty(OrderCreateBudget.PROPERTY)).thenReturn("8s");

        assertThat(budget.budgetMillis()).isEqualTo(8_000L);
    }

    @Test
    void should_fall_back_to_default_when_value_invalid() {
        when(environment.getProperty(OrderCreateBudget.PROPERTY)).thenReturn("八秒");

        assertThat(budget.budgetMillis()).isEqualTo(10_000L);
    }

    @Test
    void should_throw_service_unavailable_and_count_when_out_of_budget() {
        long alreadyExpired = System.nanoTime() - 1_000_000L;

        assertThatThrownBy(() -> budget.check(alreadyExpired, "扣减库存"))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("扣减库存")
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(ErrorCode.SERVICE_UNAVAILABLE.getCode());
        assertThat(registry.get("yichen_order_create_budget_exhausted_total")
                        .counter()
                        .count())
                .isEqualTo(1.0);
    }

    @Test
    void should_pass_when_budget_remains() {
        long deadline = budget.start();

        budget.check(deadline, "扣减库存");

        assertThat(registry.get("yichen_order_create_budget_exhausted_total")
                        .counter()
                        .count())
                .isZero();
    }
}
