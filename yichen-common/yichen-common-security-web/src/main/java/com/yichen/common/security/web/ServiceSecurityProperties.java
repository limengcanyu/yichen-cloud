package com.yichen.common.security.web;

import java.util.ArrayList;
import java.util.List;
import org.springframework.boot.context.properties.ConfigurationProperties;

/**
 * 服务安全配置。
 * internal.key: 服务间调用共享密钥，Feign 拦截器自动携带到 X-Internal-Key；
 * permitPaths: 该服务对外免登录放行的路径（登录、回调等），按需覆盖。
 */
@ConfigurationProperties(prefix = "yichen.security")
public class ServiceSecurityProperties {

    private final Internal internal = new Internal();
    private List<String> permitPaths = new ArrayList<>();

    public Internal getInternal() {
        return internal;
    }

    public List<String> getPermitPaths() {
        return permitPaths;
    }

    public void setPermitPaths(List<String> permitPaths) {
        this.permitPaths = permitPaths == null ? new ArrayList<>() : permitPaths;
    }

    public static class Internal {

        private String key = "yichen-internal-dev-key";
        private String pathPrefix = "/internal/";

        public String getKey() {
            return key;
        }

        public void setKey(String key) {
            this.key = key;
        }

        public String getPathPrefix() {
            return pathPrefix;
        }

        public void setPathPrefix(String pathPrefix) {
            this.pathPrefix = pathPrefix;
        }
    }
}
