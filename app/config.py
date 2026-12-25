"""应用配置：全部来自环境变量，带安全的默认值与校验。"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        value = default
    else:
        try:
            value = int(raw.strip())
        except ValueError:
            value = default
    if minimum is not None and value < minimum:
        value = minimum
    if maximum is not None and value > maximum:
        value = maximum
    return value


@dataclass
class Settings:
    # 服务
    app_port: int = 8787
    log_level: str = "INFO"
    # 构建版本（Docker 构建时由 Actions 注入短 commit，用于 /api/health 验证部署结果）
    build_version: str = ""

    # MySQL
    mysql_host: str = "host.docker.internal"
    mysql_port: int = 3306
    mysql_user: str = "webhook_app"
    mysql_password: str = ""
    mysql_database: str = "webhook_hub"

    # 管理后台
    admin_username: str = "admin"
    admin_password: str = ""
    session_secret: str = ""
    session_max_age: int = 43200  # 12 小时
    login_max_attempts: int = 5  # 连续失败多少次后临时锁定
    login_lock_seconds: int = 300  # 锁定时长（秒）
    cookie_secure: bool = False  # HTTPS 部署时设为 true，Cookie 只走 HTTPS

    # 只读查询 API
    read_api_token: str = ""

    # Webhook 接收
    max_body_bytes: int = 2 * 1024 * 1024
    trust_proxy_headers: bool = True

    # 数据保留
    retention_days: int = 30
    cleanup_interval_seconds: int = 3600

    # 定时任务调度
    task_poll_interval_seconds: int = 15

    # 通知发送：并发发送，单渠道失败自动重试
    notify_retry_attempts: int = 3
    notify_retry_delay_ms: int = 500

    @classmethod
    def from_env(cls) -> "Settings":
        max_body_mb = _env_int("MAX_BODY_MB", 2, minimum=1, maximum=5)
        return cls(
            app_port=_env_int("APP_PORT", 8787, minimum=1, maximum=65535),
            log_level=(os.environ.get("LOG_LEVEL") or "INFO").strip().upper(),
            build_version=(os.environ.get("APP_VERSION") or "").strip(),
            mysql_host=(os.environ.get("MYSQL_HOST") or "host.docker.internal").strip(),
            mysql_port=_env_int("MYSQL_PORT", 3306, minimum=1, maximum=65535),
            mysql_user=(os.environ.get("MYSQL_USER") or "webhook_app").strip(),
            mysql_password=os.environ.get("MYSQL_PASSWORD") or "",
            mysql_database=(os.environ.get("MYSQL_DATABASE") or "webhook_hub").strip(),
            admin_username=(os.environ.get("ADMIN_USERNAME") or "admin").strip(),
            admin_password=os.environ.get("ADMIN_PASSWORD") or "",
            session_secret=os.environ.get("SESSION_SECRET") or "",
            session_max_age=_env_int("SESSION_MAX_AGE", 43200, minimum=300, maximum=2592000),
            login_max_attempts=_env_int("LOGIN_MAX_ATTEMPTS", 5, minimum=1, maximum=50),
            login_lock_seconds=_env_int("LOGIN_LOCK_SECONDS", 300, minimum=10, maximum=86400),
            cookie_secure=_env_bool("COOKIE_SECURE", False),
            read_api_token=(os.environ.get("READ_API_TOKEN") or "").strip(),
            max_body_bytes=max_body_mb * 1024 * 1024,
            trust_proxy_headers=_env_bool("TRUST_PROXY_HEADERS", True),
            retention_days=_env_int("RETENTION_DAYS", 30, minimum=1, maximum=3650),
            cleanup_interval_seconds=_env_int("CLEANUP_INTERVAL_SECONDS", 3600, minimum=60, maximum=86400),
            task_poll_interval_seconds=_env_int("TASK_POLL_INTERVAL_SECONDS", 15, minimum=5, maximum=300),
            notify_retry_attempts=_env_int("NOTIFY_RETRY_ATTEMPTS", 3, minimum=1, maximum=5),
            notify_retry_delay_ms=_env_int("NOTIFY_RETRY_DELAY_MS", 500, minimum=0, maximum=5000),
        )

    def validate(self) -> None:
        """启动时校验关键配置，缺失则明确报错，避免带病运行。"""
        problems: list[str] = []
        if not self.admin_password:
            problems.append("ADMIN_PASSWORD 未设置（Web 管理后台登录密码）")
        if not self.session_secret or len(self.session_secret) < 16:
            problems.append("SESSION_SECRET 未设置或过短（至少 16 位随机串）")
        if not self.mysql_password:
            problems.append("MYSQL_PASSWORD 未设置")
        if problems:
            raise RuntimeError("配置缺失：\n  - " + "\n  - ".join(problems))