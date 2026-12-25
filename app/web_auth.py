"""Web 管理后台的登录会话与 CSRF 保护（签名 Cookie）。"""
from __future__ import annotations

import hashlib
import hmac
import math
import secrets
import threading
import time

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

COOKIE_NAME = "wh_session"


class LoginRateLimiter:
    """按来源 IP 统计连续登录失败次数；窗口内达到上限后临时锁定，成功登录后清零。"""

    def __init__(self, max_attempts: int = 5, lock_seconds: int = 300, clock=time.monotonic):
        self.max_attempts = max(1, int(max_attempts))
        self.lock_seconds = max(1, int(lock_seconds))
        self._clock = clock
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> list[float]:
        items = [t for t in self._failures.get(key, []) if now - t < self.lock_seconds]
        if items:
            self._failures[key] = items
        else:
            self._failures.pop(key, None)
        return items

    def retry_after(self, key: str) -> int:
        """返回还需等待的秒数；0 表示当前未锁定。"""
        now = self._clock()
        with self._lock:
            items = self._prune(key, now)
            if len(items) < self.max_attempts:
                return 0
            return max(1, math.ceil(self.lock_seconds - (now - items[0])))

    def record_failure(self, key: str) -> None:
        now = self._clock()
        with self._lock:
            items = self._prune(key, now)
            items.append(now)
            # 只保留最近 max_attempts 次，锁定从这批失败中最早的一次开始计算
            self._failures[key] = items[-self.max_attempts :]

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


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