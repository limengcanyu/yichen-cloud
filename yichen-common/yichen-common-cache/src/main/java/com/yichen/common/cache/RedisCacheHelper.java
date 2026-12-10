package com.yichen.common.cache;

import java.time.Duration;
import java.util.Optional;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.data.redis.core.StringRedisTemplate;
import tools.jackson.databind.ObjectMapper;

/**
 * 统一 Redis 读写入口。统一使用 String 模板 + JSON 编解码，
 * 不用 JDK 序列化，避免跨语言/跨版本反序列化踩坑。
 */
public class RedisCacheHelper {

    private static final Logger log = LoggerFactory.getLogger(RedisCacheHelper.class);

    private final StringRedisTemplate redisTemplate;
    private final ObjectMapper objectMapper;

    public RedisCacheHelper(StringRedisTemplate redisTemplate, ObjectMapper objectMapper) {
        this.redisTemplate = redisTemplate;
        this.objectMapper = objectMapper;
    }

    public <T> Optional<T> get(String key, Class<T> type) {
        String json = redisTemplate.opsForValue().get(key);
        if (json == null) {
            return Optional.empty();
        }
        try {
            return Optional.ofNullable(objectMapper.readValue(json, type));
        } catch (Exception ex) {
            // 缓存内容与对象结构不一致（升级字段）时直接失效重建，不影响主流程
            log.warn("缓存反序列化失败 key={}", key, ex);
            redisTemplate.delete(key);
            return Optional.empty();
        }
    }

    public void set(String key, Object value, Duration ttl) {
        try {
            redisTemplate.opsForValue().set(key, objectMapper.writeValueAsString(value), ttl);
        } catch (Exception ex) {
            throw new IllegalStateException("缓存写入失败 key=" + key, ex);
        }
    }

    public void delete(String key) {
        redisTemplate.delete(key);
    }

    public boolean exists(String key) {
        return Boolean.TRUE.equals(redisTemplate.hasKey(key));
    }

    /**
     * 尝试加锁（SET NX EX）。返回 true 表示获取成功，业务结束后务必调用 {@link #unlock(String)}。
     * 骨架内置的锁不处理锁续期，长事务场景请换 Redisson。
     */
    public boolean tryLock(String key, Duration ttl) {
        return Boolean.TRUE.equals(redisTemplate.opsForValue().setIfAbsent(key, "1", ttl));
    }

    public void unlock(String key) {
        redisTemplate.delete(key);
    }

    /**
     * 幂等标记：首次写入返回 true，重复写入返回 false。
     */
    public boolean markIfAbsent(String key, Duration ttl) {
        return tryLock(key, ttl);
    }
}
