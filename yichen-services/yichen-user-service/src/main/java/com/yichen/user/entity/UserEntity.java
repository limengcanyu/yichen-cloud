package com.yichen.user.entity;

import com.baomidou.mybatisplus.annotation.TableName;
import com.yichen.common.data.entity.BaseEntity;
import lombok.Getter;
import lombok.Setter;

@Getter
@Setter
@TableName("t_user")
public class UserEntity extends BaseEntity {

    private String username;

    /** BCrypt 散列，禁止明文、禁止可逆加密 */
    private String password;

    private String nickname;

    private String phone;

    private String email;

    /** 逗号分隔的角色，如 USER 或 USER,ADMIN */
    private String roles;

    /** 1 启用，0 禁用 */
    private Integer status;
}
