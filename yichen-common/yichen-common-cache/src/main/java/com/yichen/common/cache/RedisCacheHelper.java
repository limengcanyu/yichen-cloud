package com.yichen.common.cache;

import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import java.time.Duration;
import java.util.Optional;
import java.util.concurrent.atomic.AtomicLong;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.data.redis.core.StringRedisTemplate;
import tools.jackson.databind.ObjectMapper;

/**
 * 统一 Redis 读写入口。统一使用 String 模板 + JSON 编解码，
 * 不用 JDK 序列化，避免跨语言/跨版本反序列化踩坑。
 *
 * <p>两类方法对"Redis 不可用"的态度是相反的，这是有意设计的：
 *
 * <ul>
 *   <li><b>缓存语义</b>（{@link #get}/{@link #set}/{@link #delete}/{@link #exists}）：缓存只是加速手段，
 *       Redis 挂了应该退化成"每次都查库"，而不是让整个接口 500。所以这里捕获异常、打限流告警、
 *       按"没命中"处理。查库的代价是慢，不可用的代价是全站挂掉。
 *   <li><b>锁与幂等语义</b>（{@link #tryLock}/{@link #markIfAbsent}）：拿不到锁时不能假装拿到了。
 *       下单防重复、支付回调防重放都靠它，静默放行等于重复扣款。所以这里直接抛 503，
 *       让调用方失败——这是 fail-closed。
 * </ul>
 */
public class RedisCacheHelper {

    private static final Logger log = LoggerFactory.getLogger(RedisCacheHelper.class);

    /** 同类告警最少间隔。Redis 挂掉时每秒几十次调用，不限流会刷爆日志淹没真正的原因 */
    private static final long WARN_INTERVAL_MILLIS = 5_000L;

    private final StringRedisTemplate redisTemplate;
    private final ObjectMapper objectMapper;
    private final AtomicLong lastWarnAt = new AtomicLong(0L);

    public RedisCacheHelper(StringRedisTemplate redisTemplate, ObjectMapper objectMapper) {
        this.redisTemplate = redisTemplate;
        this.objectMapper = objectMapper;
    }

    public <T> Optional<T> get(String key, Class<T> type) {
        String json;
        try {
            json = redisTemplate.opsForValue().get(key);
        } catch (RuntimeException ex) {
            warnDegraded("get", key, ex);
            return Optional.empty();
        }
        if (json == null) {
            return Optional.empty();
        }
        try {
            return Optional.ofNullable(objectMapper.readValue(json, type));
        } catch (Exception ex) {
            // 缓存内容与对象结构不一致（升级字段）时直接失效重建，不影响主流程
            log.warn("缓存反序列化失败 key={}", key, ex);
            deleteQuietly(key);
            return Optional.empty();
        }
    }

    public void set(String key, Object value, Duration ttl) {
        try {
            redisTemplate.opsForValue().set(key, objectMapper.writeValueAsString(value), ttl);
        } catch (RuntimeException ex) {
            warnDegraded("set", key, ex);
        }
    }

    public void delete(String key) {
        try {
            redisTemplate.delete(key);
        } catch (RuntimeException ex) {
            warnDegraded("delete", key, ex);
        }
    }

    public boolean exists(String key) {
        try {
            return Boolean.TRUE.equals(redisTemplate.hasKey(key));
        } catch (RuntimeException ex) {
            warnDegraded("exists", key, ex);
            return false;
        }
    }

    /**
     * 尝试加锁（SET NX EX）。返回 true 表示获取成功，业务结束后务必调用 {@link #unlock(String)}。
     * 骨架内置的锁不处理锁续期，长事务场景请换 Redisson。
     *
     * <p>Redis 不可用时抛 503 而不是返回 false：返回 false 会被调用方当成"别人已经拿了锁"，
     * 表现为"重复提交"这种完全错误的提示；抛出去至少原因是对的。
     */
    public boolean tryLock(String key, Duration ttl) {
        try {
            return Boolean.TRUE.equals(redisTemplate.opsForValue().setIfAbsent(key, "1", ttl));
        } catch (RuntimeException ex) {
            log.error("缓存不可用，无法加锁 key={}", key, ex);
            throw new BizException(ErrorCode.SERVICE_UNAVAILABLE.getCode(), "缓存不可用，无法保证幂等，请稍后重试");
        }
    }

    public void unlock(String key) {
        // 锁没释放成功最坏是等到 TTL 过期，比中断业务好；TTL 必须有值，否则真的会泄漏
        deleteQuietly(key);
    }

    /**
     * 幂等标记：首次写入返回 true，重复写入返回 false。Redis 不可用时抛 503（见 {@link #tryLock}）。
     */
    public boolean markIfAbsent(String key, Duration ttl) {
        return tryLock(key, ttl);
    }

    private void deleteQuietly(String key) {
        try {
            redisTemplate.delete(key);
        } catch (RuntimeException ex) {
            warnDegraded("delete", key, ex);
        }
    }

    private void warnDegraded(String action, String key, RuntimeException ex) {
        long now = System.currentTimeMillis();
        long last = lastWarnAt.get();
        if (now - last >= WARN_INTERVAL_MILLIS && lastWarnAt.compareAndSet(last, now)) {
            log.warn("缓存不可用，已降级为直接查库 action={} key={}（同类告警每 5 秒最多一条）", action, key, ex);
        }
    }
}
