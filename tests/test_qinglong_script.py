from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parent.parent / "qinglong" / "check_daily_reward.py"
_spec = importlib.util.spec_from_file_location("qinglong_check_daily_reward", MODULE_PATH)
reward = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reward)


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeRequests:
    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": params, "timeout": timeout})
        if self.exc:
            raise self.exc
        return self.response


def test_match_keywords(monkeypatch):
    monkeypatch.delenv("WEBHOOK_KEYWORD_DAILY", raising=False)
    monkeypatch.delenv("WEBHOOK_KEYWORD_CLAIMED", raising=False)
    assert reward.match_keywords({"body": "[daily.reward] 每日奖励：已领取"}) is True
    assert reward.match_keywords({"text_content": "daily.reward 已领取"}) is True
    assert reward.match_keywords({"body": "[daily.reward] 未领取"}) is False
    assert reward.match_keywords({"body": "今日奖励已领取"}) is False


def test_match_keywords_supports_unicode_escaped_body(monkeypatch):
    monkeypatch.setenv("WEBHOOK_KEYWORD_DAILY", "每日委托奖励")
    monkeypatch.setenv("WEBHOOK_KEYWORD_CLAIMED", "已领取")
    item = {
        "body": r'{"message":"\u6bcf\u65e5\u59d4\u6258\u5956\u52b1\uff1a\u5df2\u9886\u53d6"}',
        "text_content": "",
    }
    assert reward.match_keywords(item) is True
    item["body"] = r'{"message":"\u6bcf\u65e5\u59d4\u6258\u5956\u52b1\uff1a\u672a\u9886\u53d6"}'
    assert reward.match_keywords(item) is False


def test_today_business_start_is_4am(monkeypatch):
    monkeypatch.delenv("WEBHOOK_DAY_START_HOUR", raising=False)
    start = reward.today_business_start()
    assert (start.hour, start.minute, start.second) == (4, 0, 0)


def test_day_start_hour_can_be_overridden(monkeypatch):
    monkeypatch.setenv("WEBHOOK_DAY_START_HOUR", "0")
    assert reward.today_business_start().hour == 0
    monkeypatch.setenv("WEBHOOK_DAY_START_HOUR", "bad")
    assert reward.today_business_start().hour == 4


def test_fetch_from_api_builds_params_and_filters(monkeypatch):
    monkeypatch.setenv("WEBHOOK_API_BASE", "http://192.168.1.10:8787")
    monkeypatch.setenv("WEBHOOK_READ_TOKEN", "read-token")
    monkeypatch.setenv("WEBHOOK_SOURCE", "bettergi")
    fake = FakeRequests(
        FakeResponse(
            200,
            {
                "ok": True,
                "count": 2,
                "items": [
                    {"id": 1, "received_at": "2026-12-18 09:00:00", "body": "[daily.reward] 已领取", "text_content": "[daily.reward] 已领取"},
                    {"id": 2, "received_at": "2026-12-18 08:00:00", "body": "其它通知", "text_content": "其它通知"},
                ],
            },
        )
    )
    monkeypatch.setattr(reward, "requests", fake)
    monkeypatch.setattr(reward, "now", lambda: reward.datetime(2026, 12, 18, 9, 0, 0))

    assert reward.has_daily_reward() is True
    call = fake.calls[0]
    assert call["url"] == "http://192.168.1.10:8787/api/messages"
    assert call["params"]["source"] == "bettergi"
    assert call["params"]["since"] == "2026-12-18 04:00:00"
    assert call["params"]["until"] == "2026-12-18 09:00:00"
    assert call["params"]["token"] == "read-token"


def test_has_daily_reward_false_when_no_match(monkeypatch):
    monkeypatch.setenv("WEBHOOK_API_BASE", "http://nas:8787")
    monkeypatch.setenv("WEBHOOK_READ_TOKEN", "t")
    fake = FakeRequests(
        FakeResponse(200, {"ok": True, "items": [{"id": 1, "body": "其他消息 without keyword"}]})
    )
    monkeypatch.setattr(reward, "requests", fake)
    monkeypatch.setattr(reward, "now", lambda: reward.datetime(2026, 12, 18, 9, 0, 0))
    assert reward.has_daily_reward() is False


def test_fetch_reports_401_clearly(monkeypatch):
    monkeypatch.setenv("WEBHOOK_API_BASE", "http://nas:8787")
    monkeypatch.setenv("WEBHOOK_READ_TOKEN", "wrong")
    monkeypatch.setattr(reward, "requests", FakeRequests(FakeResponse(401, {"ok": False})))
    with pytest.raises(RuntimeError, match="WEBHOOK_READ_TOKEN"):
        reward.fetch_from_api(reward.datetime(2026, 12, 18, 4, 0), reward.datetime(2026, 12, 18, 9, 0))


def test_fetch_retries_then_raises_on_connection_error(monkeypatch):
    monkeypatch.setenv("WEBHOOK_API_BASE", "http://nas:8787")
    monkeypatch.setenv("WEBHOOK_READ_TOKEN", "t")
    monkeypatch.setattr(reward, "requests", FakeRequests(exc=ConnectionError("refused")))
    monkeypatch.setattr(reward.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="连续"):
        reward.fetch_from_api(reward.datetime(2026, 12, 18, 4, 0), reward.datetime(2026, 12, 18, 9, 0))