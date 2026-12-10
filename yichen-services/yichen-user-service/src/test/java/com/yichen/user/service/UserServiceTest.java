package com.yichen.user.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.baomidou.mybatisplus.extension.plugins.pagination.Page;
import com.yichen.api.dto.UserAuthDTO;
import com.yichen.common.cache.CacheKeys;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.api.PageQuery;
import com.yichen.common.core.api.PageResult;
import com.yichen.common.core.context.LoginUser;
import com.yichen.common.core.context.UserContext;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.user.dto.RegisterRequest;
import com.yichen.user.dto.UpdateUserRequest;
import com.yichen.user.dto.UserResponse;
import com.yichen.user.entity.UserEntity;
import com.yichen.user.mapper.UserMapper;
import java.time.Duration;
import java.util.List;
import java.util.Optional;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.ArgumentCaptor;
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

    // ---------- 注册 ----------

    @Test
    void should_reject_register_when_username_exists() {
        when(userMapper.selectCount(any())).thenReturn(1L);

        assertThatThrownBy(() -> userService.register(new RegisterRequest("tester01", "test123456", null, null)))
                .isInstanceOf(BizException.class)
                .satisfies(
                        ex -> assertThat(((BizException) ex).getCode()).isEqualTo(ErrorCode.USERNAME_EXISTS.getCode()));

        verify(userMapper, never()).insert(any(UserEntity.class));
    }

    @Test
    void should_register_with_default_role_and_nickname_fallback() {
        when(userMapper.selectCount(any())).thenReturn(0L);
        when(passwordEncoder.encode("test123456")).thenReturn("$2a$encoded");
        when(userMapper.insert(any(UserEntity.class))).thenAnswer(invocation -> {
            invocation.getArgument(0, UserEntity.class).setId(99L);
            return 1;
        });

        // 昵称传空白串：应该回退成用户名，而不是存一个空格
        Long id = userService.register(new RegisterRequest("tester01", "test123456", "   ", null));

        assertThat(id).isEqualTo(99L);
        ArgumentCaptor<UserEntity> captor = ArgumentCaptor.forClass(UserEntity.class);
        verify(userMapper).insert(captor.capture());
        UserEntity saved = captor.getValue();
        assertThat(saved.getPassword()).isEqualTo("$2a$encoded");
        assertThat(saved.getUsername()).isEqualTo("tester01");
        assertThat(saved.getNickname()).isEqualTo("tester01");
        assertThat(saved.getRoles()).isEqualTo("USER");
        assertThat(saved.getStatus()).isEqualTo(1);
    }

    @Test
    void should_keep_given_nickname_when_registering() {
        when(userMapper.selectCount(any())).thenReturn(0L);
        when(passwordEncoder.encode(any())).thenReturn("$2a$encoded");

        userService.register(new RegisterRequest("tester02", "test123456", "测试员", null));

        ArgumentCaptor<UserEntity> captor = ArgumentCaptor.forClass(UserEntity.class);
        verify(userMapper).insert(captor.capture());
        assertThat(captor.getValue().getNickname()).isEqualTo("测试员");
    }

    // ---------- 凭证校验 ----------

    @Test
    void should_reject_authenticate_when_user_missing() {
        when(userMapper.selectOne(any())).thenReturn(null);

        assertThatThrownBy(() -> userService.authenticate("ghost", "whatever123"))
                .isInstanceOf(BizException.class)
                .satisfies(ex ->
                        assertThat(((BizException) ex).getCode()).isEqualTo(ErrorCode.USER_PASSWORD_ERROR.getCode()));
    }

    @Test
    void should_reject_authenticate_when_password_mismatch() {
        UserEntity entity = user(1L, "admin", 1);
        when(userMapper.selectOne(any())).thenReturn(entity);
        when(passwordEncoder.matches("wrong-password", "hash")).thenReturn(false);

        assertThatThrownBy(() -> userService.authenticate("admin", "wrong-password"))
                .isInstanceOf(BizException.class)
                .satisfies(ex ->
                        assertThat(((BizException) ex).getCode()).isEqualTo(ErrorCode.USER_PASSWORD_ERROR.getCode()));
    }

    @Test
    void should_reject_authenticate_when_account_disabled() {
        UserEntity entity = user(1L, "admin", 0);
        when(userMapper.selectOne(any())).thenReturn(entity);
        when(passwordEncoder.matches("admin123", "hash")).thenReturn(true);

        assertThatThrownBy(() -> userService.authenticate("admin", "admin123"))
                .isInstanceOf(BizException.class)
                .satisfies(
                        ex -> assertThat(((BizException) ex).getCode()).isEqualTo(ErrorCode.USER_DISABLED.getCode()));
    }

    @Test
    void should_return_auth_dto_when_credentials_valid() {
        UserEntity entity = user(1L, "admin", 1);
        entity.setRoles("ADMIN, USER");
        when(userMapper.selectOne(any())).thenReturn(entity);
        when(passwordEncoder.matches("admin123", "hash")).thenReturn(true);

        UserAuthDTO dto = userService.authenticate("admin", "admin123");

        assertThat(dto.userId()).isEqualTo(1L);
        assertThat(dto.username()).isEqualTo("admin");
        assertThat(dto.roles()).containsExactly("ADMIN", "USER");
        assertThat(dto.enabled()).isTrue();
    }

    // ---------- 查询与缓存 ----------

    @Test
    void should_return_cached_user_without_hitting_database() {
        UserContext.set(new LoginUser(1L, "admin", List.of("ADMIN", "USER")));
        UserResponse cached = new UserResponse(1L, "admin", "管理员", null, null, List.of("ADMIN"), 1);
        when(cacheHelper.get(any(), any())).thenReturn(Optional.of(cached));

        assertThat(userService.getById(1L)).isSameAs(cached);

        verify(userMapper, never()).selectById(any());
    }

    @Test
    void should_load_and_cache_user_when_cache_missed() {
        UserContext.set(new LoginUser(1L, "admin", List.of("ADMIN", "USER")));
        when(cacheHelper.get(any(), any())).thenReturn(Optional.empty());
        when(userMapper.selectById(1L)).thenReturn(user(1L, "admin", 1));

        UserResponse response = userService.getById(1L);

        assertThat(response.username()).isEqualTo("admin");
        verify(cacheHelper).set(eq(CacheKeys.user(1L)), any(UserResponse.class), any(Duration.class));
    }

    @Test
    void should_throw_when_reading_missing_user() {
        UserContext.set(new LoginUser(1L, "admin", List.of("ADMIN", "USER")));
        when(cacheHelper.get(any(), any())).thenReturn(Optional.empty());
        when(userMapper.selectById(404L)).thenReturn(null);

        assertThatThrownBy(() -> userService.getById(404L))
                .isInstanceOf(BizException.class)
                .satisfies(
                        ex -> assertThat(((BizException) ex).getCode()).isEqualTo(ErrorCode.USER_NOT_FOUND.getCode()));

        verify(cacheHelper, never()).set(any(), any(), any());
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

    @Test
    void should_convert_page_result() {
        UserEntity first = user(1L, "admin", 1);
        UserEntity second = user(2L, "demo", 1);
        Page<UserEntity> page = new Page<>(1, 10);
        page.setRecords(List.of(first, second));
        page.setTotal(2L);
        when(userMapper.selectPage(any(), any())).thenReturn(page);

        PageResult<UserResponse> result = userService.page(PageQuery.of(1, 10));

        assertThat(result.records()).extracting(UserResponse::username).containsExactly("admin", "demo");
        assertThat(result.total()).isEqualTo(2L);
        assertThat(result.records().get(0).roles()).containsExactly("USER");
    }

    // ---------- 修改 ----------

    @Test
    void should_forbid_updating_other_user() {
        UserContext.set(new LoginUser(2L, "demo", List.of("USER")));

        assertThatThrownBy(() -> userService.update(1L, new UpdateUserRequest("hacked", null, null)))
                .isInstanceOf(BizException.class)
                .satisfies(ex -> assertThat(((BizException) ex).getCode()).isEqualTo(403));

        verify(userMapper, never()).updateById(any(UserEntity.class));
    }

    @Test
    void should_update_only_provided_fields_and_evict_cache() {
        UserContext.set(new LoginUser(1L, "admin", List.of("ADMIN", "USER")));
        UserEntity entity = user(1L, "admin", 1);
        entity.setPhone("13800000000");
        entity.setEmail("admin@yichen.local");
        when(userMapper.selectById(1L)).thenReturn(entity);

        // 只改昵称：电话和邮箱传 null，不能被清空
        userService.update(1L, new UpdateUserRequest("新昵称", null, null));

        verify(userMapper).updateById(entity);
        assertThat(entity.getNickname()).isEqualTo("新昵称");
        assertThat(entity.getPhone()).isEqualTo("13800000000");
        assertThat(entity.getEmail()).isEqualTo("admin@yichen.local");
        verify(cacheHelper).delete(CacheKeys.user(1L));
    }

    @Test
    void should_throw_when_updating_missing_user() {
        UserContext.set(new LoginUser(1L, "admin", List.of("ADMIN", "USER")));
        when(userMapper.selectById(404L)).thenReturn(null);

        assertThatThrownBy(() -> userService.update(404L, new UpdateUserRequest("x", null, null)))
                .isInstanceOf(BizException.class)
                .satisfies(
                        ex -> assertThat(((BizException) ex).getCode()).isEqualTo(ErrorCode.USER_NOT_FOUND.getCode()));
    }

    private static UserEntity user(Long id, String username, int status) {
        UserEntity entity = new UserEntity();
        entity.setId(id);
        entity.setUsername(username);
        entity.setPassword("hash");
        entity.setNickname(username);
        entity.setRoles("USER");
        entity.setStatus(status);
        return entity;
    }
}
