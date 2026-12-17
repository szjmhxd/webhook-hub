from __future__ import annotations

from datetime import datetime, timedelta

from app.config import Settings
from app.db import compute_cleanup_plan
from app.main import _cleanup_once


class CleanupFakeStore:
    def __init__(self, messages):
        self.messages = messages

    def cleanup_expired(self, retention_days, now=None):
        cutoff = (now or datetime.now()) - timedelta(days=retention_days)
        before = len(self.messages)
        self.messages = [m for m in self.messages if m["received_at"] >= cutoff]
        return before - len(self.messages)


def test_cleanup_once_respects_retention_days():
    now = datetime.now()
    store = CleanupFakeStore(
        [
            {"id": 1, "received_at": now - timedelta(days=1)},
            {"id": 2, "received_at": now - timedelta(days=29)},
            {"id": 3, "received_at": now - timedelta(days=31)},
            {"id": 4, "received_at": now - timedelta(days=100)},
        ]
    )
    settings = Settings(retention_days=30)
    deleted = _cleanup_once(store, settings)
    assert deleted == 2
    assert [m["id"] for m in store.messages] == [1, 2]


def test_compute_cleanup_plan_per_title_overrides():
    now = datetime(2026, 12, 18, 12, 0, 0)
    rows = [
        {"title": "global-one", "retention_days": None},
        {"title": "custom-7", "retention_days": 7},
        {"title": "forever", "retention_days": 0},
        {"title": "custom-90", "retention_days": 90},
        # 兼容旧数据/缺字段的行按全局处理
        {},
    ]
    custom, global_cutoff, permanent = compute_cleanup_plan(rows, global_days=30, now=now)
    assert dict(custom) == {
        "custom-7": now - timedelta(days=7),
        "custom-90": now - timedelta(days=90),
    }
    assert permanent == ["forever"]
    assert global_cutoff == now - timedelta(days=30)


def test_compute_cleanup_plan_without_overrides():
    now = datetime(2026, 12, 18, 12, 0, 0)
    custom, global_cutoff, permanent = compute_cleanup_plan(
        [{"title": "a", "retention_days": None}, {"title": "b", "retention_days": None}],
        global_days=30,
        now=now,
    )
    assert custom == []
    assert permanent == []
    assert global_cutoff == now - timedelta(days=30)