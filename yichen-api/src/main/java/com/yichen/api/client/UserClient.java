package com.yichen.api.client;

import com.yichen.api.dto.UserAuthDTO;
import com.yichen.api.dto.UserAuthRequest;
import com.yichen.common.core.api.Result;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;

/**
 * 认证场景的用户服务调用。登录链路上不能降级，因此不配置 fallback，
 * 下游故障时直接抛错，避免"假登录成功"。
 */
@FeignClient(name = "yichen-user-service", path = "/internal/users", contextId = "userClient")
public interface UserClient {

    @PostMapping("/authenticate")
    Result<UserAuthDTO> authenticate(@RequestBody UserAuthRequest request);
}
