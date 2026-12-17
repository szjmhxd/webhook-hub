"""时间工具：业务统一使用 Asia/Shanghai（UTC+8）。"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")


def now_tz() -> datetime:
    """当前时间（带 Asia/Shanghai 时区）。"""
    return datetime.now(TZ)


def now_naive() -> datetime:
    """当前时间（Asia/Shanghai，无 tzinfo，用于写 MySQL DATETIME）。"""
    return datetime.now(TZ).replace(tzinfo=None)


def today_4am_naive(now: datetime | None = None) -> datetime:
    """今日 04:00 业务日界（Asia/Shanghai，无 tzinfo）。"""
    base = now or now_naive()
    return base.replace(hour=4, minute=0, second=0, microsecond=0)