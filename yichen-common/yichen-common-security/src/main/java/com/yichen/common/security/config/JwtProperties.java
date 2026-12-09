package com.yichen.common.security.config;

import org.springframework.boot.context.properties.ConfigurationProperties;

import java.time.Duration;
import java.util.Base64;

/**
 * JWT 配置。secret 必须是 Base64 编码的 32 字节以上密钥（HS256 要求 >= 256 bit）。
 * 生产环境请通过 Nacos 配置中心 + 环境变量注入，禁止写进代码仓库。
 */
@ConfigurationProperties(prefix = "yichen.security.jwt")
public class JwtProperties {

    private String secret;
    private String issuer = "yichen-cloud";
    private Duration accessTokenTtl = Duration.ofHours(2);
    private Duration refreshTokenTtl = Duration.ofDays(7);

    public byte[] decodedSecret() {
        if (secret == null || secret.isBlank()) {
            throw new IllegalStateException("yichen.security.jwt.secret 未配置");
        }
        byte[] bytes = Base64.getDecoder().decode(secret);
        if (bytes.length < 32) {
            throw new IllegalStateException("yichen.security.jwt.secret 解码后必须不少于 32 字节");
        }
        return bytes;
    }

    public String getSecret() {
        return secret;
    }

    public void setSecret(String secret) {
        this.secret = secret;
    }

    public String getIssuer() {
        return issuer;
    }

    public void setIssuer(String issuer) {
        this.issuer = issuer;
    }

    public Duration getAccessTokenTtl() {
        return accessTokenTtl;
    }

    public void setAccessTokenTtl(Duration accessTokenTtl) {
        this.accessTokenTtl = accessTokenTtl;
    }

    public Duration getRefreshTokenTtl() {
        return refreshTokenTtl;
    }

    public void setRefreshTokenTtl(Duration refreshTokenTtl) {
        this.refreshTokenTtl = refreshTokenTtl;
    }
}