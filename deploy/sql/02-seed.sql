-- ============================================================
-- 演示数据：本地跑通"登录 -> 下单 -> 支付 -> 订单变已支付"链路
-- 两个账号密码均为 admin123（BCrypt 散列）
-- ============================================================

SET NAMES utf8mb4;

USE yichen_user;

INSERT INTO t_user (id, username, password, nickname, phone, roles, status, create_by, update_by, deleted, version)
VALUES (1, 'admin', '$2y$10$AbznD/GZQgitoEDwuwf5we.749nqVA/Xipc7SwsN7TFBRhtBymSE6', '管理员', NULL, 'ADMIN,USER', 1, 1, 1, 0, 0),
       (2, 'demo', '$2y$10$AbznD/GZQgitoEDwuwf5we.749nqVA/Xipc7SwsN7TFBRhtBymSE6', '演示用户', NULL, 'USER', 1, 2, 2, 0, 0)
ON DUPLICATE KEY UPDATE username = VALUES(username);

USE yichen_product;

INSERT INTO t_product (id, name, category, price, description, status, create_by, update_by, deleted, version)
VALUES (1001, '机械键盘 87 键', '外设', 399.00, '热插拔轴体，适合长时间编码', 'ON_SALE', 1, 1, 0, 0),
       (1002, '27 寸 4K 显示器', '显示器', 1899.00, 'IPS 面板，Type-C 反向供电', 'ON_SALE', 1, 1, 0, 0),
       (1003, '人体工学椅', '家具', 1299.00, '腰托可调，网面透气', 'ON_SALE', 1, 1, 0, 0)
ON DUPLICATE KEY UPDATE name = VALUES(name);

USE yichen_inventory;

INSERT INTO t_inventory (id, product_id, available, locked, create_by, update_by, deleted, version)
VALUES (9001, 1001, 100, 0, 1, 1, 0, 0),
       (9002, 1002, 50, 0, 1, 1, 0, 0),
       (9003, 1003, 10, 0, 1, 1, 0, 0)
ON DUPLICATE KEY UPDATE available = VALUES(available);