package com.yichen.order.support;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.HashSet;
import java.util.Set;
import java.util.regex.Pattern;
import org.junit.jupiter.api.Test;

/**
 * 订单号的唯一性是下单链路的前置条件：一旦重复，唯一索引会让整个下单失败，
 * 而这时库存已经扣过了，只能回滚——等于用一次失败换一次无意义的库存抖动。
 */
class OrderNoGeneratorTest {

    private static final Pattern FORMAT = Pattern.compile("^OD\\d{20}$");

    @Test
    void should_keep_expected_format() {
        String orderNo = OrderNoGenerator.next();

        // OD + 14 位时间 + 2 位节点 + 4 位序列 = 22 位，远小于表字段的 32 位
        assertThat(orderNo).matches(FORMAT);
        assertThat(orderNo.length()).isLessThanOrEqualTo(32);
    }

    @Test
    void should_never_repeat_within_a_burst() {
        // 老实现是"秒级时间 + 4 位随机"，20 并发下同一秒有 5 个订单就撞了。
        // 这里连发 5000 个，全部放在同一个集合里检查
        int count = 5000;
        Set<String> generated = new HashSet<>(count * 2);
        for (int i = 0; i < count; i++) {
            generated.add(OrderNoGenerator.next());
        }

        assertThat(generated).hasSize(count);
    }
}
