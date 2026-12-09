# Nacos 配置中心示例

所有服务通过 `spring.config.import: optional:nacos:...` 拉取配置，**配置中心不是启动必需项**：
本地 `application.yml` 已包含可运行的完整配置，Nacos 上的同名配置会覆盖本地值，用于环境差异化与热更新。

## 命名约定

| 配置 | Data ID | Group | 说明 |
| --- | --- | --- | --- |
| 公共配置 | `yichen-common.yaml` | `YICHEN` | 所有服务共享，如内部密钥、日志级别 |
| 服务配置 | `yichen-{service}.yaml` | `YICHEN` | 单服务覆盖，如 `yichen-order-service.yaml` |

## 导入方式（已在各服务 application.yml 中配置）

```yaml
spring:
  config:
    import:
      - optional:nacos:yichen-common.yaml?group=YICHEN&refreshEnabled=true
      - optional:nacos:${spring.application.name}.yaml?group=YICHEN&refreshEnabled=true
```

## 使用步骤

1. 访问 http://127.0.0.1:8848/nacos （本地已关闭鉴权，默认账号 nacos/nacos 仅在开启鉴权时需要）。
2. 配置管理 → 配置列表 → 新建配置，Data ID 填 `yichen-common.yaml`，Group 填 `YICHEN`，格式选 YAML。
3. 粘贴本目录对应文件内容，发布。
4. 修改配置后，带 `@RefreshScope` 的 Bean 会自动刷新；普通配置需重启。

> 生产环境请开启 Nacos 鉴权、使用独立命名空间（如 `prod`），并通过 `NACOS_NAMESPACE` 环境变量注入。