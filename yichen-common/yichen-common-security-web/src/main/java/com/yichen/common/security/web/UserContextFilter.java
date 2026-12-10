package com.yichen.common.security.web;

import com.yichen.common.core.context.LoginUser;
import com.yichen.common.core.context.UserContext;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.util.List;
import org.springframework.security.core.Authentication;
import org.springframework.security.core.GrantedAuthority;
import org.springframework.security.core.context.SecurityContextHolder;
import org.springframework.security.oauth2.jwt.Jwt;
import org.springframework.security.oauth2.server.resource.authentication.JwtAuthenticationToken;
import org.springframework.web.filter.OncePerRequestFilter;

/**
 * 把 SecurityContext 中的 JWT 还原成业务可用的 {@link UserContext}，
 * 业务代码不再直接依赖 Spring Security，同时保证请求结束清理 ThreadLocal。
 */
public class UserContextFilter extends OncePerRequestFilter {

    @Override
    protected void doFilterInternal(HttpServletRequest request, HttpServletResponse response, FilterChain chain)
            throws ServletException, IOException {
        try {
            Authentication authentication = SecurityContextHolder.getContext().getAuthentication();
            if (authentication instanceof JwtAuthenticationToken jwtAuthentication) {
                UserContext.set(toLoginUser(jwtAuthentication));
            }
            chain.doFilter(request, response);
        } finally {
            UserContext.clear();
        }
    }

    private LoginUser toLoginUser(JwtAuthenticationToken authentication) {
        Jwt jwt = authentication.getToken();
        List<String> roles = authentication.getAuthorities().stream()
                .map(GrantedAuthority::getAuthority)
                .filter(authority -> authority.startsWith("ROLE_"))
                .map(authority -> authority.substring("ROLE_".length()))
                .toList();
        return new LoginUser(Long.valueOf(jwt.getSubject()), jwt.getClaimAsString("username"), roles);
    }
}
