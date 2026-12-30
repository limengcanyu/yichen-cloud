# 静默住在容器里，不是住在群里

152~157 把静默的时间维度、边界（自愈会被吞）、作用域（matchers 宽度）、
过期后升级引擎怎么补喊、文案怎么说清「那一段是静的」、静默账跨重启都量过一遍。
但这六轮都默认一件事：**那条静默还在那儿**。

这一轮问的是它的住址。

## 现象

静默不存在群里，也不存在 Prometheus 里，只存在 Alertmanager 的 `/alertmanager` 目录。

`prom/alertmanager` 镜像自己声明了 `VOLUME /alertmanager`，所以哪怕 compose 里什么都没写，
容器也"有一个卷"——但那是**匿名卷**：容器被删（不是 restart）时，compose 再建的新容器
会拿到一块新的空地板。

本机实测（`/tmp/exp158b.log`）：

```
建静默 b08e5179（7 分钟）→ 探针 suppressed、sink 0 条
docker rm -f yichen-cloud-alertmanager-1
docker compose up -d alertmanager     # 卷 37991cd6… → c5f278ba…
新建的容器里 active 静默 0 条；探针回 active；sink 收到 2 条（firing + resolved）
```

也就是说：`docker compose down && up`、换镜像重建、机器上换个部署脚本跑一遍——
人以为「这个故障我按住了两小时」，其实重建后第一轮就在喊，而且**没有任何人被告知静默没了**。

再量细一点，丢不丢还取决于 AM **怎么死**（`/tmp/exp158e.log`、`/tmp/exp158f.log`）：

| 怎么死 | 结果 |
| --- | --- |
| `docker stop`（SIGTERM，优雅停）→ start | 静默还在；建完 0.2 秒就停也保得住 |
| `docker rm -f`（SIGKILL）→ compose up | 静默丢了 |

原因不在 kill 本身，而在**落盘时机**：AM 平时把静默放在内存，写到 `/alertmanager/silences`
发生在优雅退出那一刻。SIGKILL 没有那一刻，于是「上次优雅退出之后新建的静默」全丢。

所以这轮要修的是两件不同的事：

1. **地板要有名字**：命名卷，容器重建还是同一块地板；
2. **要有停机窗口**：`stop_grace_period: 30s`，SIGTERM 那一下有时间把它写下去。

## 改法

`deploy/docker-compose.yml`（alertmanager 服务）：

```yaml
    volumes:
      - ./alertmanager/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro
      - alertmanager-data:/alertmanager
    stop_grace_period: 30s
```

文件末尾加顶层 `volumes: alertmanager-data:`。

不动的部分：告警规则、AM 路由、sink / 适配器 / 升级引擎全都没改。这轮只改「静默住在哪儿、
死的时候给不给它时间」，所以脚本只碰 AM 容器。

## 手测清单（本机）

这条行为只能靠真 `stop` / `rm -f` / 重建 Alertmanager 容器来量。做第一版自动化时，
把这一步写进 CI 被安全策略按「强制清理与重建容器」拦下——于是这一轮**不放脚本、不加 CI 步骤**，
证据是手测日志：

| 步骤 | 观测 |
| --- | --- |
| 建静默 → 注入探针 | `suppressed`、`silencedBy` 指认、sink 0 条 |
| `docker stop` + `start`（SIGTERM） | 静默还在；建完 0.2 秒就停也保得住（落盘就在优雅退出那一刻） |
| `rm -f` + `compose up`（匿名卷） | 卷 `37991cd6…` → `c5f278ba…`；active 静默 0 条；探针回 active；sink 2 条（firing + resolved） |
| 换命名卷后 `rm -f` + `up` | 卷不变（`yichen-cloud_alertmanager-data`）；已落盘那条仍在、仍 suppressed |
| 重建后新建一条、1.5 秒内 `rm -f` | 新那条丢，老那条还在；被它按住的探针回 active、进群 1 条 |

「落过盘的丢不掉、没落盘的丢定了」是这轮最该记住的一句：它把粗糙的「重部署必丢」
拆成两个窗口，也解释了 `stop_grace_period` 存在的意义——它保证每次正常停机都有落盘窗口，
于是"未落盘窗口"只剩「新建静默后、下一次优雅停机前就被 SIGKILL」这一段。

## 实测

| 日志 | 内容 |
| --- | --- |
| `/tmp/exp158b.log` | 匿名卷：`rm -f` + `up` → 卷换、静默 0 条、探针 active、sink 收到 |
| `/tmp/exp158d.log` | 命名卷：`rm -f` + `up` → 卷不变、已落盘的那条仍在 |
| `/tmp/exp158e.log` | 两种死法对照：SIGTERM 保住、SIGKILL 丢 |
| `/tmp/exp158f.log` | 建完 0.2 秒就停机，静默仍保住 |

## 三个坑（本轮真踩到的）

| 坑 | 现象 | 修法 |
| --- | --- | --- |
| 「重部署就会丢」结论太粗 | 已落盘的那条扛得住强杀，丢的只是"上次优雅停之后新建的" | 结论按落盘状态分两半写 |
| `HostConfig.StopTimeout` 取不到 | 新 Docker 把它放在 `.Config.StopTimeout`，旧模板直接报 "map has no entry" | 只能从 `.Config.StopTimeout` 读 |
| `compose up --force-recreate` 不换卷 | 卷名还是原来那串，看起来"没丢"其实只是没重建 | 要复现真实重建必须 `rm -f` + `up` |

## 仍会丢的那一段（写清楚，不假装修好了）

- 新建静默后、下一次优雅停机之前被 SIGKILL / OOM / 宿主机断电 → 这条静默丢。
- 丢失没有任何提示：AM 不会说「我有 0 条静默」，群里也不会说「你的静默没了」。
- 命名卷只解决「重建换地板」；`stop_grace_period` 只解决「正常停机有没有时间写」。
  真正的止损办法是**静默别建太长**，以及重建后先看一眼台账（`/api/v2/silences`）。
