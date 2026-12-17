from __future__ import annotations

from datetime import datetime, timedelta

from app.config import Settings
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