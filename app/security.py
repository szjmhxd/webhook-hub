"""Token 校验：静态 Token 与动态 Token（标题明文 + UTC+8 日期密钥 + HMAC-SHA256）。"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .timeutil import TZ, now_tz

DEFAULT_DATE_FORMAT = "YYYYMMDD"
DEFAULT_DATE_TZ = "Asia/Shanghai"
DEFAULT_ALGORITHM = "HMAC-SHA256"
DEFAULT_TOKEN_LENGTH = 32
DEFAULT_WINDOW = 1
MIN_TOKEN_LENGTH = 16
MAX_TOKEN_LENGTH = 64

_ALGORITHMS = {
    "HMAC-SHA256": hashlib.sha256,
    "HMAC-SHA1": hashlib.sha1,
}

# 自定义日期格式只允许这些字符，防止奇怪输入
_FORMAT_ALLOWED_RE = re.compile(r"^[YMDHms\-_:/ .]+$")
_TOKEN_RE = re.compile(r"YYYY|MM|DD|HH|mm|ss")


def generate_static_token() -> str:
    """生成 ≥32 位随机静态 Token（URL 安全）。"""
    return secrets.token_urlsafe(32)


def mask_token(token: str | None) -> str:
    """页面脱敏显示：保留首尾各 4 位。"""
    if not token:
        return "—"
    if len(token) <= 10:
        return "•" * len(token)
    return f"{token[:4]}{'•' * 8}{token[-4:]}"


def normalize_dynamic_rule(raw: dict[str, Any] | None, title: str) -> dict[str, Any]:
    """合并默认值并做类型/范围校正，得到最终生效的动态 Token 规则。"""
    raw = raw or {}
    clear_text = str(raw.get("clear_text") or "").strip() or title
    date_tz = str(raw.get("date_tz") or DEFAULT_DATE_TZ).strip() or DEFAULT_DATE_TZ
    try:
        ZoneInfo(date_tz)
    except (ZoneInfoNotFoundError, ValueError):
        date_tz = DEFAULT_DATE_TZ

    date_format = str(raw.get("date_format") or DEFAULT_DATE_FORMAT).strip() or DEFAULT_DATE_FORMAT
    if not _FORMAT_ALLOWED_RE.match(date_format) or not _TOKEN_RE.search(date_format):
        date_format = DEFAULT_DATE_FORMAT

    algorithm = str(raw.get("algorithm") or DEFAULT_ALGORITHM).strip().upper()
    if algorithm not in _ALGORITHMS:
        algorithm = DEFAULT_ALGORITHM

    try:
        token_length = int(raw.get("token_length") or DEFAULT_TOKEN_LENGTH)
    except (TypeError, ValueError):
        token_length = DEFAULT_TOKEN_LENGTH
    token_length = max(MIN_TOKEN_LENGTH, min(MAX_TOKEN_LENGTH, token_length))

    try:
        window = int(raw.get("window") if raw.get("window") is not None else DEFAULT_WINDOW)
    except (TypeError, ValueError):
        window = DEFAULT_WINDOW
    window = max(0, min(10, window))

    return {
        "clear_text": clear_text,
        "date_tz": date_tz,
        "date_format": date_format,
        "algorithm": algorithm,
        "token_length": token_length,
        "window": window,
    }


def _period_unit(date_format: str) -> str:
    """根据日期格式判断动态 Token 的更换周期单位。"""
    if "ss" in date_format:
        return "second"
    if "mm" in date_format:
        return "minute"
    if "HH" in date_format:
        return "hour"
    return "day"


def _format_key(dt: datetime, date_format: str) -> str:
    """把 YYYY/MM/DD/HH/mm/ss 占位符替换成实际日期字符串。"""
    mapping = {
        "YYYY": f"{dt.year:04d}",
        "MM": f"{dt.month:02d}",
        "DD": f"{dt.day:02d}",
        "HH": f"{dt.hour:02d}",
        "mm": f"{dt.minute:02d}",
        "ss": f"{dt.second:02d}",
    }
    out: list[str] = []
    i = 0
    while i < len(date_format):
        if date_format[i : i + 4] == "YYYY":
            out.append(mapping["YYYY"])
            i += 4
        elif date_format[i : i + 2] in mapping:
            out.append(mapping[date_format[i : i + 2]])
            i += 2
        else:
            out.append(date_format[i])
            i += 1
    return "".join(out)


def _shift(dt: datetime, unit: str, steps: int) -> datetime:
    if unit == "second":
        return dt + timedelta(seconds=steps)
    if unit == "minute":
        return dt + timedelta(minutes=steps)
    if unit == "hour":
        return dt + timedelta(hours=steps)
    return dt + timedelta(days=steps)


def _hmac_hex(key: str, message: str, algorithm: str) -> str:
    digestmod = _ALGORITHMS.get(algorithm.upper(), hashlib.sha256)
    return hmac.new(key.encode("utf-8"), message.encode("utf-8"), digestmod).hexdigest()


def compute_dynamic_token(title: str, rule: dict[str, Any] | None, when: datetime | None = None) -> str:
    """按规则计算某一时刻的动态 Token。

    默认规则：明文 = 标题，密钥 = UTC+8 日期（YYYYMMDD），HMAC-SHA256 小写十六进制取前 32 位。
    """
    effective = normalize_dynamic_rule(rule, title)
    moment = when or now_tz()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TZ)
    tz = ZoneInfo(effective["date_tz"])
    local = moment.astimezone(tz)
    key = _format_key(local, effective["date_format"])
    digest = _hmac_hex(key, effective["clear_text"], effective["algorithm"])
    return digest[: effective["token_length"]]


def candidate_dynamic_tokens(title: str, rule: dict[str, Any] | None, when: datetime | None = None) -> list[str]:
    """当前时间及容错窗口内的所有可能 Token（去重）。"""
    effective = normalize_dynamic_rule(rule, title)
    moment = when or now_tz()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TZ)
    tz = ZoneInfo(effective["date_tz"])
    local = moment.astimezone(tz)
    unit = _period_unit(effective["date_format"])
    tokens: list[str] = []
    for step in range(-effective["window"], effective["window"] + 1):
        shifted = _shift(local, unit, step)
        key = _format_key(shifted, effective["date_format"])
        token = _hmac_hex(key, effective["clear_text"], effective["algorithm"])[: effective["token_length"]]
        if token not in tokens:
            tokens.append(token)
    return tokens


def next_change(rule: dict[str, Any] | None, title: str, when: datetime | None = None) -> tuple[datetime, int]:
    """返回 (下次变更时间, 距离下次变更的秒数)，用于页面倒计时。"""
    effective = normalize_dynamic_rule(rule, title)
    moment = when or now_tz()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TZ)
    tz = ZoneInfo(effective["date_tz"])
    local = moment.astimezone(tz)
    unit = _period_unit(effective["date_format"])
    if unit == "second":
        nxt = (local + timedelta(seconds=1)).replace(microsecond=0)
    elif unit == "minute":
        nxt = (local + timedelta(minutes=1)).replace(second=0, microsecond=0)
    elif unit == "hour":
        nxt = (local + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    else:
        nxt = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    seconds = max(0, int((nxt - local).total_seconds()))
    return nxt, seconds


def extract_provided_token(row: dict[str, Any], path_token: str | None, header_token: str | None) -> str | None:
    """按该标题允许的传递方式（路径 / 请求头）取出请求携带的 Token。"""
    if row.get("token_in_path") and path_token:
        return path_token
    if row.get("token_in_header") and header_token:
        return header_token
    return None


def verify_token(row: dict[str, Any], provided: str | None, when: datetime | None = None) -> bool:
    """校验 Token。mode=off 直接通过；缺失一律不通过。"""
    mode = row.get("token_mode") or "static"
    if mode == "off":
        return True
    if not provided:
        return False
    if mode == "static":
        expected = row.get("token") or ""
        if not expected:
            return False
        return hmac.compare_digest(provided, expected)
    if mode == "dynamic":
        title = row.get("title") or ""
        for candidate in candidate_dynamic_tokens(title, row.get("dynamic_rule"), when):
            if hmac.compare_digest(provided, candidate):
                return True
        return False
    return False


# ---------- 可选：入站请求 HMAC 签名与防重放 ----------
SIGNATURE_HEADER = "x-webhook-signature"
TIMESTAMP_HEADER = "x-webhook-timestamp"


class ReplayCache:
    """请求签名防重放缓存（进程内，按 TTL 自动过期）。"""

    def __init__(self) -> None:
        self._items: dict[str, float] = {}
        self._lock = threading.Lock()

    def check_and_add(self, key: str, now: float, ttl: int) -> bool:
        """首次出现返回 True；TTL 内重复出现返回 False。"""
        with self._lock:
            expired = [k for k, exp in self._items.items() if exp <= now]
            for k in expired:
                self._items.pop(k, None)
            if self._items.get(key, 0) > now:
                return False
            self._items[key] = now + max(1, int(ttl))
            return True


def compute_request_signature(secret: str, timestamp: str, body_bytes: bytes) -> str:
    """计算签名：hex(HMAC-SHA256(secret, f"{timestamp}." + body_bytes))。"""
    message = timestamp.encode("utf-8") + b"." + (body_bytes or b"")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_webhook_signature(
    secret: str,
    window_seconds: int,
    timestamp_header: str | None,
    signature_header: str | None,
    body_bytes: bytes,
    *,
    now: float,
    replay_cache: ReplayCache | None = None,
    replay_key: str = "",
) -> tuple[bool, str, int]:
    """校验入站签名。返回 (是否通过, 错误信息, HTTP 状态码)。"""
    if not timestamp_header or not signature_header:
        return False, "missing signature headers", 401
    timestamp = str(timestamp_header).strip()
    try:
        ts_value = int(timestamp)
    except (TypeError, ValueError):
        return False, "invalid timestamp", 401
    if abs(now - ts_value) > max(1, int(window_seconds)):
        return False, "expired timestamp", 401
    provided = str(signature_header).strip().lower()
    if provided.startswith("sha256="):
        provided = provided[len("sha256=") :]
    expected = compute_request_signature(secret, timestamp, body_bytes)
    if not hmac.compare_digest(provided, expected):
        return False, "invalid signature", 401
    if replay_cache is not None:
        cache_key = f"{replay_key}:{timestamp}:{expected}"
        if not replay_cache.check_and_add(cache_key, now, max(1, int(window_seconds))):
            return False, "replayed request", 409
    return True, "", 200