"""Agent 临时接入密钥：生成、哈希、权限范围校验。"""
from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import datetime

from fastapi import Request
from fastapi.responses import JSONResponse

from .timeutil import now_naive

log = logging.getLogger("webhook_hub.agent_auth")

# 临时 Key 可授予的权限范围（写入管理页面与文档）
AGENT_SCOPES: dict[str, str] = {
    "sessions:read": "查看会话配置",
    "sessions:write": "创建、修改、删除会话",
    "tasks:read": "查看定时任务与运行日志",
    "tasks:write": "创建、修改、删除定时任务及通知配置",
    "tasks:run": "立即运行任务、发送测试通知",
    "messages:read": "查看消息记录",
}

DEFAULT_AGENT_SCOPES = list(AGENT_SCOPES.keys())
KEY_PREFIX = "whk_"
MIN_TTL_MINUTES = 1
MAX_TTL_MINUTES = 1440
DEFAULT_TTL_MINUTES = 60


def hash_agent_api_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def generate_agent_api_key() -> tuple[str, str, str]:
    """返回 (完整明文 Key, 展示用前缀, SHA-256 哈希)。数据库只保存前缀和哈希。"""
    prefix = secrets.token_hex(4)
    secret = secrets.token_urlsafe(32)
    key = f"{KEY_PREFIX}{prefix}_{secret}"
    return key, prefix, hash_agent_api_key(key)


def normalize_scopes(raw: list[str] | tuple[str, ...] | None) -> list[str]:
    """过滤并去重权限范围，保持 AGENT_SCOPES 的顺序。"""
    wanted = {str(s).strip() for s in (raw or []) if str(s).strip()}
    return [scope for scope in AGENT_SCOPES if scope in wanted]


def _as_datetime(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def agent_key_status(row: dict, now: datetime | None = None) -> tuple[str, int]:
    """返回 (状态 active/expired/revoked, 剩余秒数)。"""
    current = now or now_naive()
    if row.get("revoked_at"):
        return "revoked", 0
    expires_at = _as_datetime(row.get("expires_at"))
    if expires_at is None or expires_at <= current:
        return "expired", 0
    return "active", int((expires_at - current).total_seconds())


def extract_agent_key(request: Request) -> str:
    """从 Authorization: Bearer <key> 或 X-API-Key 读取临时 Key。"""
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("x-api-key") or "").strip()


def authenticate_agent(request: Request, required_scope: str | None = None):
    """校验临时 Key 与权限范围。

    成功返回 (key_row, None)；失败返回 (None, JSONResponse)。
    """
    token = extract_agent_key(request)
    if not token:
        return None, JSONResponse(
            status_code=401,
            content={"ok": False, "error": "missing api key (use Authorization: Bearer <key>)"},
        )
    store = request.app.state.store
    try:
        row = store.get_agent_api_key_by_hash(hash_agent_api_key(token))
    except Exception as exc:  # noqa: BLE001
        log.error("校验 Agent 临时 Key 失败: %s", exc)
        return None, JSONResponse(status_code=503, content={"ok": False, "error": "storage unavailable"})
    if not row:
        return None, JSONResponse(status_code=401, content={"ok": False, "error": "invalid api key"})
    current = now_naive()
    if row.get("revoked_at"):
        return None, JSONResponse(status_code=401, content={"ok": False, "error": "api key revoked"})
    expires_at = _as_datetime(row.get("expires_at"))
    if expires_at is None or expires_at <= current:
        return None, JSONResponse(status_code=401, content={"ok": False, "error": "api key expired"})
    scopes = row.get("scopes") or []
    if required_scope and required_scope not in scopes:
        return None, JSONResponse(
            status_code=403,
            content={
                "ok": False,
                "error": f"missing scope: {required_scope}",
                "required_scope": required_scope,
                "key_scopes": scopes,
            },
        )
    try:
        ip = request.client.host if request.client else None
        store.touch_agent_api_key(int(row["id"]), current, ip)
    except Exception as exc:  # noqa: BLE001
        log.warning("更新 Agent Key 最近使用时间失败（不影响本次请求）: %s", exc)
    return row, None