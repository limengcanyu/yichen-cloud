package com.yichen.common.security.web;

import com.yichen.common.core.constant.CommonConstants;
import com.yichen.common.core.enums.ErrorCode;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import org.springframework.web.filter.OncePerRequestFilter;

/**
 * 内部接口守卫：/internal/** 必须携带与服务端一致的 X-Internal-Key。
 * 服务注册到 Nacos 后内部接口同样可被直连，仅靠网络隔离不够，这一层是必需的。
 */
public class InternalApiKeyFilter extends OncePerRequestFilter {

    private final ServiceSecurityProperties properties;

    public InternalApiKeyFilter(ServiceSecurityProperties properties) {
        this.properties = properties;
    }

    @Override
    protected boolean shouldNotFilter(HttpServletRequest request) {
        return !request.getRequestURI().startsWith(properties.getInternal().getPathPrefix());
    }

    @Override
    protected void doFilterInternal(HttpServletRequest request, HttpServletResponse response, FilterChain chain)
            throws ServletException, IOException {
        String provided = request.getHeader(CommonConstants.HEADER_INTERNAL_KEY);
        String expected = properties.getInternal().getKey();
        if (provided == null
                || expected == null
                || !MessageDigest.isEqual(
                        provided.getBytes(StandardCharsets.UTF_8), expected.getBytes(StandardCharsets.UTF_8))) {
            SecurityResponseWriter.write(
                    response, HttpServletResponse.SC_UNAUTHORIZED, ErrorCode.UNAUTHORIZED, "内部接口调用凭证无效");
            return;
        }
        chain.doFilter(request, response);
    }
}
