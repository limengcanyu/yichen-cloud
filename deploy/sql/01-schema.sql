-- ============================================================
-- yichen-cloud 初始化脚本（按库隔离，服务之间不共享数据库）
-- 由 docker-entrypoint-initdb.d 在 MySQL 首次启动时自动执行
-- ============================================================

SET NAMES utf8mb4;

CREATE DATABASE IF NOT EXISTS yichen_user DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
CREATE DATABASE IF NOT EXISTS yichen_product DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
CREATE DATABASE IF NOT EXISTS yichen_inventory DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
CREATE DATABASE IF NOT EXISTS yichen_order DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
CREATE DATABASE IF NOT EXISTS yichen_payment DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;

-- ---------------- 用户库 ----------------
USE yichen_user;

CREATE TABLE IF NOT EXISTS t_user
(
    id          BIGINT       NOT NULL COMMENT '主键（雪花 ID）',
    username    VARCHAR(32)  NOT NULL COMMENT '登录名',
    password    VARCHAR(100) NOT NULL COMMENT 'BCrypt 散列',
    nickname    VARCHAR(32)           DEFAULT NULL COMMENT '昵称',
    phone       VARCHAR(20)           DEFAULT NULL COMMENT '手机号',
    email       VARCHAR(64)           DEFAULT NULL COMMENT '邮箱',
    roles       VARCHAR(64)  NOT NULL DEFAULT 'USER' COMMENT '角色，逗号分隔',
    status      TINYINT      NOT NULL DEFAULT 1 COMMENT '1 启用 0 禁用',
    create_time DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    create_by   BIGINT                DEFAULT NULL,
    update_by   BIGINT                DEFAULT NULL,
    deleted     TINYINT      NOT NULL DEFAULT 0 COMMENT '逻辑删除',
    version     INT          NOT NULL DEFAULT 0 COMMENT '乐观锁',
    PRIMARY KEY (id),
    UNIQUE KEY uk_username (username)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4 COMMENT ='用户表';

-- ---------------- 商品库 ----------------
USE yichen_product;

CREATE TABLE IF NOT EXISTS t_product
(
    id          BIGINT         NOT NULL COMMENT '主键',
    name        VARCHAR(64)    NOT NULL COMMENT '商品名称',
    category    VARCHAR(32)             DEFAULT NULL COMMENT '分类',
    price       DECIMAL(12, 2) NOT NULL COMMENT '售价（元）',
    description VARCHAR(500)            DEFAULT NULL COMMENT '描述',
    status      VARCHAR(16)    NOT NULL DEFAULT 'ON_SALE' COMMENT 'ON_SALE / OFF_SALE',
    sales_count BIGINT         NOT NULL DEFAULT 0 COMMENT '累计销量，由订单创建事件异步累加，允许滞后',
    create_time DATETIME       NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time DATETIME       NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    create_by   BIGINT                  DEFAULT NULL,
    update_by   BIGINT                  DEFAULT NULL,
    deleted     TINYINT        NOT NULL DEFAULT 0,
    version     INT            NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    KEY idx_name (name)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4 COMMENT ='商品表';

-- ---------------- 库存库 ----------------
USE yichen_inventory;

CREATE TABLE IF NOT EXISTS t_inventory
(
    id          BIGINT   NOT NULL COMMENT '主键',
    product_id  BIGINT   NOT NULL COMMENT '商品 ID',
    available   INT      NOT NULL DEFAULT 0 COMMENT '可售库存',
    locked      INT      NOT NULL DEFAULT 0 COMMENT '锁定库存',
    create_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    create_by   BIGINT            DEFAULT NULL,
    update_by   BIGINT            DEFAULT NULL,
    deleted     TINYINT  NOT NULL DEFAULT 0,
    version     INT      NOT NULL DEFAULT 0 COMMENT '乐观锁，扣减并发控制',
    PRIMARY KEY (id),
    UNIQUE KEY uk_product_id (product_id)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4 COMMENT ='库存表';

CREATE TABLE IF NOT EXISTS t_inventory_log
(
    id          BIGINT      NOT NULL COMMENT '主键',
    order_no    VARCHAR(32) NOT NULL COMMENT '订单号',
    product_id  BIGINT      NOT NULL COMMENT '商品 ID',
    quantity    INT         NOT NULL COMMENT '数量',
    type        VARCHAR(16) NOT NULL COMMENT 'DEDUCT / ROLLBACK',
    create_time DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    create_by   BIGINT               DEFAULT NULL,
    update_by   BIGINT               DEFAULT NULL,
    deleted     TINYINT     NOT NULL DEFAULT 0,
    version     INT         NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    -- 同一订单同一商品同一类型只允许一条流水：既是台账，也是扣减/回滚的幂等闸门
    UNIQUE KEY uk_order_product_type (order_no, product_id, type)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4 COMMENT ='库存流水表';

-- ---------------- 订单库 ----------------
USE yichen_order;

CREATE TABLE IF NOT EXISTS t_order
(
    id           BIGINT         NOT NULL COMMENT '主键',
    order_no     VARCHAR(32)    NOT NULL COMMENT '订单号',
    user_id      BIGINT         NOT NULL COMMENT '下单用户',
    total_amount DECIMAL(12, 2) NOT NULL COMMENT '订单总额',
    status       VARCHAR(20)    NOT NULL COMMENT 'PENDING_PAYMENT / PAID / CANCELLED（超时关闭）',
    payment_no   VARCHAR(40)             DEFAULT NULL COMMENT '支付单号',
    remark       VARCHAR(200)            DEFAULT NULL COMMENT '备注',
    stock_released    TINYINT      NOT NULL DEFAULT 0 COMMENT '库存是否已回补：0-否 1-是',
    release_attempts  INT          NOT NULL DEFAULT 0 COMMENT '库存回补失败次数，超过阈值转人工',
    create_time  DATETIME       NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time  DATETIME       NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    create_by    BIGINT                  DEFAULT NULL,
    update_by    BIGINT                  DEFAULT NULL,
    deleted      TINYINT        NOT NULL DEFAULT 0,
    version      INT            NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    UNIQUE KEY uk_order_no (order_no),
    KEY idx_user_id (user_id),
    KEY idx_status_create (status, create_time),
    -- 库存回补重试只捞 status='CANCELLED' AND stock_released=0 的少量单，
    -- 没有这个索引时 order by id 只能按主键正序扫穿整张订单表（20 万行实测 129ms）
    KEY idx_release_pending (status, stock_released, id)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4 COMMENT ='订单表';

CREATE TABLE IF NOT EXISTS t_order_item
(
    id           BIGINT         NOT NULL COMMENT '主键',
    order_no     VARCHAR(32)    NOT NULL COMMENT '订单号',
    product_id   BIGINT         NOT NULL COMMENT '商品 ID',
    product_name VARCHAR(64)    NOT NULL COMMENT '下单时商品名快照',
    price        DECIMAL(12, 2) NOT NULL COMMENT '下单时单价快照',
    quantity     INT            NOT NULL COMMENT '数量',
    create_time  DATETIME       NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time  DATETIME       NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    create_by    BIGINT                  DEFAULT NULL,
    update_by    BIGINT                  DEFAULT NULL,
    deleted      TINYINT        NOT NULL DEFAULT 0,
    version      INT            NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    KEY idx_order_no (order_no)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4 COMMENT ='订单明细表';

CREATE TABLE IF NOT EXISTS t_order_event_outbox
(
    id              BIGINT      NOT NULL COMMENT '主键',
    event_id        VARCHAR(64) NOT NULL COMMENT '事件唯一 ID，消费端幂等键，重试时保持不变',
    topic           VARCHAR(64) NOT NULL COMMENT '目标 topic',
    biz_key         VARCHAR(64) NOT NULL COMMENT '分区键（order_no），同单事件落同一分区',
    payload         TEXT        NOT NULL COMMENT '已编码的事件信封 JSON',
    status          VARCHAR(16) NOT NULL COMMENT 'PENDING 待投递 / SENT 已投递 / DEAD 重试用尽',
    attempts        INT         NOT NULL DEFAULT 0 COMMENT '投递失败次数',
    next_retry_time DATETIME    NOT NULL COMMENT '下次可投递时间（指数退避）',
    last_error      VARCHAR(500)         DEFAULT NULL COMMENT '最近一次失败原因，排查用',
    create_time     DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time     DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    create_by       BIGINT               DEFAULT NULL,
    update_by       BIGINT               DEFAULT NULL,
    deleted         TINYINT     NOT NULL DEFAULT 0,
    version         INT         NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    -- 一张单一条事件，天然唯一；重放/并发都不会插两条
    UNIQUE KEY uk_event_id (event_id),
    -- 中继只捞 status='PENDING' AND next_retry_time <= now() 的少量行
    KEY idx_due (status, next_retry_time, id)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4 COMMENT ='订单事件本地消息表（事务性 outbox）';

-- ---------------- 支付库 ----------------
USE yichen_payment;

CREATE TABLE IF NOT EXISTS t_refund
(
    id          BIGINT         NOT NULL COMMENT '主键',
    refund_no   VARCHAR(40)    NOT NULL COMMENT '退款单号',
    order_no    VARCHAR(32)    NOT NULL COMMENT '订单号',
    payment_no  VARCHAR(40)    NOT NULL COMMENT '原支付单号',
    amount      DECIMAL(12, 2) NOT NULL COMMENT '退款金额',
    status      VARCHAR(20)    NOT NULL COMMENT 'REQUIRED 待退款 / REFUNDING 退款中 / REFUNDED 已退款 / FAILED 转人工 / UNKNOWN 渠道超时结果未知（不自动重试，等人工对账）',
    reason      VARCHAR(200)            DEFAULT NULL COMMENT '退款原因',
    attempts    INT            NOT NULL DEFAULT 0 COMMENT '已尝试次数',
    fail_reason VARCHAR(200)            DEFAULT NULL COMMENT '最后一次失败原因',
    refund_time DATETIME                DEFAULT NULL COMMENT '退款完成时间',
    -- 执行租约：调渠道前先抢，抢不到说明别的线程正在退，避免同一张单退多次
    executing_until DATETIME            DEFAULT NULL COMMENT '执行租约到期时间',
    create_time DATETIME       NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time DATETIME       NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    create_by   BIGINT                  DEFAULT NULL,
    update_by   BIGINT                  DEFAULT NULL,
    deleted     TINYINT        NOT NULL DEFAULT 0,
    version     INT            NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    UNIQUE KEY uk_refund_no (refund_no),
    -- 一个订单最多一笔退款：重复的支付事件由它兜住，不会退两次
    UNIQUE KEY uk_order_no (order_no),
    KEY idx_status (status),
    -- 退款重试按 update_time 升序捞单（失败一次就排到队尾，靠它轮转）。
    -- 注意这里必须是单列：写成 (status, update_time) 时，status IN (a,b) 会拆成两个区间，
    -- 合并后不保证按 update_time 全局有序，MySQL 仍然 filesort——实测 10 万行上慢 20 倍。
    KEY idx_update_time (update_time)
) ENGINE = InnoDB
DEFAULT CHARSET = utf8mb4 COMMENT ='退款单';

CREATE TABLE IF NOT EXISTS t_payment
(
    id          BIGINT         NOT NULL COMMENT '主键',
    payment_no  VARCHAR(40)    NOT NULL COMMENT '支付单号',
    order_no    VARCHAR(32)    NOT NULL COMMENT '订单号',
    user_id     BIGINT         NOT NULL COMMENT '付款用户',
    amount      DECIMAL(12, 2) NOT NULL COMMENT '支付金额',
    status      VARCHAR(20)    NOT NULL COMMENT 'WAIT_PAY / PAID / CLOSED',
    pay_time    DATETIME                DEFAULT NULL COMMENT '支付完成时间',
    channel     VARCHAR(20)             DEFAULT NULL COMMENT '支付渠道：mock / wechat / alipay',
    channel_trade_no VARCHAR(64)        DEFAULT NULL COMMENT '渠道流水号，对账与查重用',
    create_time DATETIME       NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time DATETIME       NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    create_by   BIGINT                  DEFAULT NULL,
    update_by   BIGINT                  DEFAULT NULL,
    deleted     TINYINT        NOT NULL DEFAULT 0,
    version     INT            NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    UNIQUE KEY uk_payment_no (payment_no),
    -- 同一订单最多一个待支付单：并发建单由它兜底，抢输的线程回查复用
    UNIQUE KEY uk_order_status (order_no, status),
    -- 同一渠道流水号只允许落一次，挡住渠道侧的重复通知
    UNIQUE KEY uk_channel_trade_no (channel, channel_trade_no),
    -- 主动查单按 (status, create_time) 扫窗口，存量清理也走这条索引
    KEY idx_status_create (status, create_time)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4 COMMENT ='支付单表';

-- 支付单状态流水。主动查单、关单同步、存量清理都会改状态，
-- 出问题时"这条单为什么变成 CLOSED"必须能从表里查出来，而不是靠翻容器日志。
CREATE TABLE IF NOT EXISTS t_payment_status_log
(
    id          BIGINT      NOT NULL COMMENT '主键',
    payment_no  VARCHAR(40) NOT NULL COMMENT '支付单号',
    order_no    VARCHAR(32) NOT NULL COMMENT '订单号',
    from_status VARCHAR(20) NOT NULL COMMENT '变更前状态',
    to_status   VARCHAR(20) NOT NULL COMMENT '变更后状态',
    reason      VARCHAR(40) NOT NULL COMMENT '原因：ORDER_CANCELLED / ORDER_MISSING / CALLBACK / QUERY / CLOSE',
    create_time DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    create_by   BIGINT               DEFAULT NULL,
    update_by   BIGINT               DEFAULT NULL,
    deleted     TINYINT     NOT NULL DEFAULT 0,
    version     INT         NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    -- 同一支付单同一个原因只记一次：重跑清理任务不会刷出重复流水
    UNIQUE KEY uk_payment_reason (payment_no, reason),
    KEY idx_order_no (order_no)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4 COMMENT ='支付单状态流水';