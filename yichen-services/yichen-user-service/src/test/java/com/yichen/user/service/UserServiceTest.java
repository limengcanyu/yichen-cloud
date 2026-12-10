package com.yichen.user.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.context.LoginUser;
import com.yichen.common.core.context.UserContext;
import com.yichen.common.core.exception.BizException;
import com.yichen.user.dto.UpdateUserRequest;
import com.yichen.user.entity.UserEntity;
import com.yichen.user.mapper.UserMapper;
import java.util.List;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.InjectMocks;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;
import org.springframework.security.crypto.password.PasswordEncoder;

@ExtendWith(MockitoExtension.class)
class UserServiceTest {

    @Mock
    private UserMapper userMapper;

    @Mock
    private PasswordEncoder passwordEncoder;

    @Mock
    private RedisCacheHelper cacheHelper;

    @InjectMocks
    private UserService userService;

    @AfterEach
    void tearDown() {
        UserContext.clear();
    }

    @Test
    void should_forbid_updating_other_user() {
        UserContext.set(new LoginUser(2L, "demo", List.of("USER")));

        assertThatThrownBy(() -> userService.update(1L, new UpdateUserRequest("hacked", null, null)))
                .isInstanceOf(BizException.class)
                .satisfies(ex -> assertThat(((BizException) ex).getCode()).isEqualTo(403));

        verify(userMapper, never()).updateById(any(UserEntity.class));
    }

    @Test
    void should_forbid_reading_other_user() {
        UserContext.set(new LoginUser(2L, "demo", List.of("USER")));

        assertThatThrownBy(() -> userService.getById(1L))
                .isInstanceOf(BizException.class)
                .satisfies(ex -> assertThat(((BizException) ex).getCode()).isEqualTo(403));
    }

    @Test
    void should_allow_admin_to_read_other_user() {
        UserContext.set(new LoginUser(1L, "admin", List.of("ADMIN", "USER")));
        UserEntity entity = new UserEntity();
        entity.setId(2L);
        entity.setUsername("demo");
        entity.setRoles("USER");
        entity.setStatus(1);
        when(cacheHelper.get(any(), any())).thenReturn(java.util.Optional.empty());
        when(userMapper.selectById(2L)).thenReturn(entity);

        assertThat(userService.getById(2L).username()).isEqualTo("demo");
    }
}
