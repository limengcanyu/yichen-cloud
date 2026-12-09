package com.yichen.payment.callback;

import org.springframework.boot.context.properties.ConfigurationProperties;
import org.springframework.stereotype.Component;

import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.Map;

/**
 * 回调配置。每个渠道一个密钥：{@code yichen.payment.callback.channels.<channel>.secret}。
 * 密钥缺失时该渠道的回调一律拒绝（宁可拒绝，不可无签名放行）。
 */
@Component
@ConfigurationProperties(prefix = "yichen.payment.callback")
public class PaymentCallbackProperties {

    private Map<String, Channel> channels = new LinkedHashMap<>();

    /** 允许的时间戳偏差，默认 5 分钟 */
    private Duration maxSkew = Duration.ofMinutes(5);

    /** nonce 去重保留时长，应大于等于 maxSkew */
    private Duration nonceTtl = Duration.ofMinutes(10);

    public Map<String, Channel> getChannels() {
        return channels;
    }

    public void setChannels(Map<String, Channel> channels) {
        this.channels = channels;
    }

    public Duration getMaxSkew() {
        return maxSkew;
    }

    public void setMaxSkew(Duration maxSkew) {
        this.maxSkew = maxSkew;
    }

    public Duration getNonceTtl() {
        return nonceTtl;
    }

    public void setNonceTtl(Duration nonceTtl) {
        this.nonceTtl = nonceTtl;
    }

    public static class Channel {

        private String secret;

        public String getSecret() {
            return secret;
        }

        public void setSecret(String secret) {
            this.secret = secret;
        }
    }
}
