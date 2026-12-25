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
  search_text  MEDIUMTEXT   NULL COMMENT '关键词检索文本：解码 JSON 转义、省略图片 base64',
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
  image_fields    JSON NULL COMMENT '消息内嵌图片字段路径数组，如 ["screenshot","extra.pic"]；留空自动扫描',
  signature_secret VARCHAR(255) NULL COMMENT '可选：入站请求 HMAC 签名密钥，NULL=不启用（兼容只能填静态 URL 的发送端）',
  signature_window_seconds INT NOT NULL DEFAULT 300 COMMENT '签名时间戳允许偏差秒数（30~3600）',
  created_at      DATETIME NOT NULL,
  updated_at      DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS session_tasks (
  id              BIGINT AUTO_INCREMENT PRIMARY KEY,
  title           VARCHAR(64) NOT NULL COMMENT '所属会话标识 titles.title',
  name            VARCHAR(80) NOT NULL COMMENT '任务名称',
  enabled         TINYINT(1) NOT NULL DEFAULT 1,
  cron_expr       TEXT NOT NULL COMMENT 'cron 表达式，每行一条（5 段，Asia/Shanghai）',
  scope_type      ENUM('today','recent','recent_min','all') NOT NULL DEFAULT 'today' COMMENT '查询时间范围',
  day_start_hour  TINYINT NOT NULL DEFAULT 4 COMMENT 'today 模式的业务日起点小时',
  scope_hours     INT NOT NULL DEFAULT 24 COMMENT 'recent 模式回溯小时数',
  scope_minutes   INT NULL COMMENT 'recent_min 模式回溯分钟数',
  condition_logic ENUM('all','any') NOT NULL DEFAULT 'all' COMMENT '同一消息需满足全部/任一条件',
  conditions      JSON NULL COMMENT '条件列表：{type: keyword|field_equals|field_contains, path, value}',
  notify_when     ENUM('matched','unmatched') NOT NULL DEFAULT 'matched' COMMENT '匹配到/未匹配到时通知',
  notifiers       JSON NULL COMMENT '任务单独的通知渠道配置：[{type: webhook|websocket|email|pushplus|xxtui, config: {...}}]',
  last_run_at     DATETIME NULL,
  last_status     VARCHAR(16) NULL COMMENT 'notified/skipped/failed',
  last_message    TEXT NULL,
  created_at      DATETIME NOT NULL,
  updated_at      DATETIME NOT NULL,
  KEY idx_task_title (title),
  KEY idx_task_enabled (enabled)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS task_run_logs (
  id           BIGINT AUTO_INCREMENT PRIMARY KEY,
  task_id      BIGINT       NOT NULL COMMENT '关联 session_tasks.id',
  title        VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '所属会话标识（冗余保存，便于任务删除后清理）',
  task_name    VARCHAR(80)  NOT NULL DEFAULT '' COMMENT '任务名称快照',
  ran_at       DATETIME     NOT NULL COMMENT '运行时间，Asia/Shanghai',
  trigger_type VARCHAR(16)  NOT NULL DEFAULT 'schedule' COMMENT '触发方式：schedule 定时 / manual 手动',
  status       VARCHAR(16)  NOT NULL COMMENT 'notified/skipped/partial/failed',
  message      TEXT         NULL COMMENT '运行结果说明',
  created_at   DATETIME     NOT NULL,
  KEY idx_task_ran_at (task_id, ran_at),
  KEY idx_task_log_title (title)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS app_settings (
  setting_key   VARCHAR(64) PRIMARY KEY COMMENT '配置键',
  setting_value TEXT        NULL COMMENT '配置值（JSON 或纯文本）',
  updated_at    DATETIME    NOT NULL,
  updated_by    VARCHAR(128) NULL COMMENT '最后修改人',
  created_at    DATETIME    NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS agent_api_keys (
  id           BIGINT AUTO_INCREMENT PRIMARY KEY,
  name         VARCHAR(80)  NOT NULL COMMENT '用途/领取人备注',
  key_prefix   VARCHAR(16)  NOT NULL COMMENT 'Key 前缀（仅用于列表识别）',
  key_hash     CHAR(64)     NOT NULL UNIQUE COMMENT 'Key 的 SHA-256 哈希，不保存明文',
  scopes       JSON         NOT NULL COMMENT '权限范围数组，如 ["sessions:read","tasks:write"]',
  expires_at   DATETIME     NOT NULL COMMENT '过期时间，Asia/Shanghai',
  created_at   DATETIME     NOT NULL,
  created_by   VARCHAR(80)  NULL COMMENT '创建人（管理后台账号）',
  last_used_at DATETIME     NULL,
  last_used_ip VARCHAR(64)  NULL,
  revoked_at   DATETIME     NULL COMMENT '吊销时间，NULL=未吊销',
  KEY idx_agent_key_expires (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;