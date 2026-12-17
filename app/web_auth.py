"""Web 管理后台的登录会话与 CSRF 保护（签名 Cookie）。"""
from __future__ import annotations

import hashlib
import hmac
import secrets

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

COOKIE_NAME = "wh_session"


def _serializer(secret: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(secret, salt="webhook-hub-session")


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def verify_credentials(username: str, password: str, expected_username: str, expected_password: str) -> bool:
    """常量时间比较账号密码，避免时序侧信道。"""
    if not expected_username or not expected_password:
        return False
    user_ok = hmac.compare_digest(_digest(username or ""), _digest(expected_username))
    pass_ok = hmac.compare_digest(_digest(password or ""), _digest(expected_password))
    return user_ok and pass_ok


def create_session(username: str, secret: str) -> tuple[str, str]:
    """生成 (Cookie 值, CSRF Token)。"""
    csrf = secrets.token_urlsafe(24)
    cookie_value = _serializer(secret).dumps({"u": username, "csrf": csrf})
    return cookie_value, csrf


def load_session(cookie_value: str | None, secret: str, max_age: int) -> dict | None:
    """校验 Cookie 签名与有效期，返回 {"u":..., "csrf":...} 或 None。"""
    if not cookie_value or not secret:
        return None
    try:
        data = _serializer(secret).loads(cookie_value, max_age=max_age)
    except (SignatureExpired, BadSignature):
        return None
    if not isinstance(data, dict) or not data.get("u") or not data.get("csrf"):
        return None
    return data


def verify_csrf(session: dict | None, provided: str | None) -> bool:
    if not session or not provided:
        return False
    return hmac.compare_digest(str(session.get("csrf", "")), str(provided))