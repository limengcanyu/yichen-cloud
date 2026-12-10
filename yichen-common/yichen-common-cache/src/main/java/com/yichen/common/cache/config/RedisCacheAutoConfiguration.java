package com.yichen.common.cache.config;

import com.yichen.common.cache.RedisCacheHelper;
import org.springframework.boot.autoconfigure.AutoConfiguration;
import org.springframework.boot.autoconfigure.condition.ConditionalOnClass;
import org.springframework.boot.autoconfigure.condition.ConditionalOnMissingBean;
import org.springframework.context.annotation.Bean;
import org.springframework.data.redis.core.StringRedisTemplate;
import tools.jackson.databind.ObjectMapper;

/**
 * 缓存能力装配。ObjectMapper 使用 Spring Boot 4 默认的 Jackson 3 实例，保持全局序列化规则一致。
 */
@AutoConfiguration
@ConditionalOnClass(StringRedisTemplate.class)
public class RedisCacheAutoConfiguration {

    @Bean
    @ConditionalOnMissingBean
    public RedisCacheHelper redisCacheHelper(StringRedisTemplate stringRedisTemplate, ObjectMapper objectMapper) {
        return new RedisCacheHelper(stringRedisTemplate, objectMapper);
    }
}
