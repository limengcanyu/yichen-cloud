package com.yichen.common.web.filter;

import com.yichen.common.core.constant.CommonConstants;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.util.UUID;
import org.slf4j.MDC;
import org.springframework.web.filter.OncePerRequestFilter;

/**
 * 链路 ID 兜底。正常情况下 traceId 由 micrometer tracing 写入 MDC，
 * 当观测组件未启用（如本地单测、压测压掉采样）时，这里补一个，保证日志与响应头始终可关联。
 */
public class TraceIdFilter extends OncePerRequestFilter {

    @Override
    protected void doFilterInternal(HttpServletRequest request, HttpServletResponse response, FilterChain chain)
            throws ServletException, IOException {
        boolean owner = false;
        if (MDC.get(CommonConstants.MDC_TRACE_ID) == null) {
            String incoming = request.getHeader(CommonConstants.HEADER_TRACE_ID);
            MDC.put(
                    CommonConstants.MDC_TRACE_ID,
                    incoming == null || incoming.isBlank()
                            ? UUID.randomUUID().toString().replace("-", "")
                            : incoming);
            owner = true;
        }
        response.setHeader(CommonConstants.HEADER_TRACE_ID, MDC.get(CommonConstants.MDC_TRACE_ID));
        try {
            chain.doFilter(request, response);
        } finally {
            if (owner) {
                MDC.remove(CommonConstants.MDC_TRACE_ID);
            }
        }
    }
}
