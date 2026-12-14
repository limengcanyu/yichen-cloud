package com.yichen.order.support;

import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.MeterRegistry;
import java.time.Duration;
import org.springframework.boot.convert.DurationStyle;
import org.springframework.core.env.Environment;
import org.springframework.stereotype.Component;

/**
 * 下单链路的响应时间预算。
 *
 * <p>网关 {@code response-timeout} 是 15 秒。下单要串行经过商品查询、扣库存、落单、建支付单，
 * 每一段都有自己的超时，但**加起来**没有上限——任一环节慢一点，四段叠起来就能过 15 秒。
 * 那时网关先返回 504，order 的线程却还在跑：单落了、库存扣了，用户看到的是失败。
 * 这类"用户看到失败、系统其实成功"的单，用户重试就是重复下单，不重试就是钱货两空。
 *
 * <p>所以把预算显式化：进 {@code create} 时记一个 deadline，每个远程调用之前查一次剩余量。
 * 不够了就**在还能安全收手的地方中止**，返回 503 让用户重试，而不是让网关先超时。
 * 预算小于网关超时才有意义，默认 10 秒，留 5 秒给序列化、网络和网关自己。
 *
 * <p>每次从 {@link Environment} 读而不是构造时注入 final 字段：Nacos 改完要能立即生效
 * （构造器注入的 final 字段改配置不重启就不变，这是热刷新那一轮踩过的坑）。
 */
@Component
public class OrderCreateBudget {

    /** 配置项，支持 {@code 10s} / {@code 8000ms} 这类写法 */
    public static final String PROPERTY = "yichen.order.create-budget";

    /** 没配就用 10 秒：小于网关 15 秒，留出余量 */
    private static final Duration DEFAULT_BUDGET = Duration.ofSeconds(10);

    private final Environment environment;
    private final Counter exhausted;

    public OrderCreateBudget(Environment environment, MeterRegistry registry) {
        this.environment = environment;
        this.exhausted = Counter.builder("yichen_order_create_budget_exhausted_total")
                .description("因为响应预算耗尽而在中途主动中止的下单请求数")
                .register(registry);
    }

    /** 当前生效的预算毫秒数，配置非法时回落到默认值而不是让下单全挂 */
    public long budgetMillis() {
        String raw = environment.getProperty(PROPERTY);
        if (raw == null || raw.isBlank()) {
            return DEFAULT_BUDGET.toMillis();
        }
        try {
            long millis = DurationStyle.detectAndParse(raw).toMillis();
            return millis > 0 ? millis : DEFAULT_BUDGET.toMillis();
        } catch (RuntimeException ex) {
            return DEFAULT_BUDGET.toMillis();
        }
    }

    /** 本次请求的截止时刻（{@link System#nanoTime()} 口径） */
    public long start() {
        return System.nanoTime() + budgetMillis() * 1_000_000L;
    }

    public long remainingMillis(long deadlineNanos) {
        return (deadlineNanos - System.nanoTime()) / 1_000_000L;
    }

    /**
     * 到点之前的中止检查。{@code stage} 是即将开始的步骤名，只用于日志和报错文案——
     * 排查时要能一眼看出"卡在扣库存前"还是"卡在建支付单前"。
     */
    public void check(long deadlineNanos, String stage) {
        long remaining = remainingMillis(deadlineNanos);
        if (remaining > 0) {
            return;
        }
        exhausted.increment();
        throw new BizException(ErrorCode.SERVICE_UNAVAILABLE, "下单响应已超出预算，为避免前端超时后重复下单，本次在「" + stage + "」前中止，请稍后重试");
    }
}
