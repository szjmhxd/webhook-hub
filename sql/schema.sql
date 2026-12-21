-- Webhook Hub 表结构（应用启动时也会自动执行 CREATE TABLE IF NOT EXISTS）
-- 首次部署请先用管理员账号执行：
--   CREATE DATABASE IF NOT EXISTS webhook_hub DEFAULT CHARSET utf8mb4 COLLATE utf8mb4_unicode_ci;
--   CREATE USER 'webhook_app'@'%' IDENTIFIED BY '强密码';
--   GRANT SELECT, INSERT, UPDATE, DELETE ON webhook_hub.* TO 'webhook_app'@'%';
--   CREATE USER 'webhook_ro'@'%' IDENTIFIED BY '只读密码';
--   GRANT SELECT ON webhook_hub.messages TO 'webhook_ro'@'%';

CREATE TABLE IF NOT EXISTS messages (
  id           BIGINT AUTO_INCREMENT PRIMARY KEY,
  source       VARCHAR(64)  NOT NULL COMMENT '来源（标题 title），如 bettergi / uptime / gitlab',
  received_at  DATETIME     NOT NULL COMMENT '接收时间，Asia/Shanghai',
  method       VARCHAR(10)  NOT NULL,
  content_type VARCHAR(255),
  remote_ip    VARCHAR(64),
  body         LONGTEXT     NOT NULL COMMENT '原始 body',
  text_content MEDIUMTEXT   COMMENT '提取出的可读文本，供关键词检索',
  KEY idx_received_at (received_at),
  KEY idx_source_time (source, received_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS titles (
  id              BIGINT AUTO_INCREMENT PRIMARY KEY,
  title           VARCHAR(64)  NOT NULL UNIQUE COMMENT 'URL 路径中的标题标识',
  display_name    VARCHAR(128) COMMENT '显示名/备注',
  enabled         TINYINT(1)   NOT NULL DEFAULT 1,
  token_mode      ENUM('off','static','dynamic') NOT NULL DEFAULT 'static' COMMENT 'Token 校验模式',
  token           VARCHAR(128) NULL COMMENT '静态 Token',
  token_in_path   TINYINT(1)   NOT NULL DEFAULT 1 COMMENT '允许路径传 Token',
  token_in_header TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '允许 X-Webhook-Token 头传 Token',
  ip_policy       ENUM('none','whitelist','blacklist') NOT NULL DEFAULT 'none' COMMENT 'IP 策略',
  ip_list         TEXT NULL COMMENT 'IP/CIDR 列表，逗号或换行分隔',
  dynamic_rule    JSON NULL COMMENT '动态 Token 规则：clear_text/date_tz/date_format/algorithm/token_length/window',
  retention_days  INT NULL DEFAULT NULL COMMENT '消息保留天数：NULL=跟随全局 RETENTION_DAYS，0=永久保留，>0=单独天数',
  read_token_mode ENUM('global','static','dynamic') NOT NULL DEFAULT 'global' COMMENT '查询 API Token 模式：跟随全局/静态/动态',
  read_token      VARCHAR(128) NULL COMMENT '静态查询 API Token',
  read_dynamic_rule JSON NULL COMMENT '动态查询 API Token 规则（结构同 dynamic_rule）',
  display_fields  JSON NULL COMMENT '消息列表页突出展示的关键字段路径数组，如 ["event","result"]',
  created_at      DATETIME NOT NULL,
  updated_at      DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;