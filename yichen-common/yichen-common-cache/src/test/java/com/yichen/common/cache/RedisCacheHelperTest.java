package com.yichen.common.cache;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatCode;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import com.yichen.common.core.exception.BizException;
import java.time.Duration;
import java.util.Optional;
import org.junit.jupiter.api.Test;
import org.springframework.data.redis.RedisConnectionFailureException;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.ValueOperations;
import tools.jackson.databind.json.JsonMapper;

/**
 * Redis 不可用时，缓存语义必须降级、锁语义必须失败——这两类方法的态度是相反的，
 * 写错任何一边都是线上事故：降级写错是查询全挂，失败写错是重复扣款。
 */
class RedisCacheHelperTest {

    private final StringRedisTemplate template = mock(StringRedisTemplate.class);

    @SuppressWarnings("unchecked")
    private final ValueOperations<String, String> ops = mock(ValueOperations.class);

    private final RedisCacheHelper helper =
            new RedisCacheHelper(template, JsonMapper.builder().build());

    private final RedisConnectionFailureException down =
            new RedisConnectionFailureException("Unable to connect to Redis");

    private void redisDown() {
        when(template.opsForValue()).thenReturn(ops);
        when(ops.get(anyString())).thenThrow(down);
        // set 返回 void，只能 doThrow 形式
        doThrow(down).when(ops).set(anyString(), anyString(), any(Duration.class));
        when(ops.setIfAbsent(anyString(), anyString(), any(Duration.class))).thenThrow(down);
        when(ops.setIfAbsent(anyString(), anyString(), any(Duration.class))).thenThrow(down);
        when(template.delete(anyString())).thenThrow(down);
        when(template.hasKey(anyString())).thenThrow(down);
    }

    @Test
    void should_return_empty_instead_of_throwing_when_redis_down() {
        redisDown();

        // 缓存没命中而已，调用方会去查库
        assertThat(helper.get("k", String.class)).isEqualTo(Optional.empty());
    }

    @Test
    void should_swallow_write_failure_when_redis_down() {
        redisDown();

        // 写缓存失败不影响本次响应，最多下次还要查库
        assertThatCode(() -> helper.set("k", "v", Duration.ofMinutes(5))).doesNotThrowAnyException();
    }

    @Test
    void should_swallow_delete_failure_when_redis_down() {
        redisDown();

        // 删缓存失败最坏是脏数据多留一个 TTL，比抛异常中断业务好
        assertThatCode(() -> helper.delete("k")).doesNotThrowAnyException();
        assertThatCode(() -> helper.unlock("lock:k")).doesNotThrowAnyException();
    }

    @Test
    void should_treat_exists_as_absent_when_redis_down() {
        redisDown();

        assertThat(helper.exists("k")).isFalse();
    }

    @Test
    void should_fail_with_503_instead_of_pretending_lock_acquired_when_redis_down() {
        redisDown();

        // fail-closed：拿不到锁就拒绝，绝不能返回 false（会被当成"重复提交"）或 true（会重复扣款）
        assertThatThrownBy(() -> helper.tryLock("lock:od1", Duration.ofMinutes(1)))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("缓存不可用")
                .extracting(ex -> ((BizException) ex).getCode())
                .isEqualTo(503);
    }

    @Test
    void should_fail_mark_if_absent_when_redis_down() {
        redisDown();

        assertThatThrownBy(() -> helper.markIfAbsent("idem:od1", Duration.ofMinutes(1)))
                .isInstanceOf(BizException.class);
    }

    @Test
    void should_return_hit_value_when_redis_healthy() {
        when(template.opsForValue()).thenReturn(ops);
        when(ops.get("k")).thenReturn("{\"name\":\"book\"}");

        assertThat(helper.get("k", Sample.class)).map(Sample::name).contains("book");
    }

    private record Sample(String name) {}
}
