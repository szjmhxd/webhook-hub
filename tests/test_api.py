from __future__ import annotations

from datetime import datetime

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

READ_TOKEN = "read-token-1234567890"


class FakeApiStore:
    def __init__(self):
        self.last_args = None

    def ensure_schema(self):
        pass

    def close(self):
        pass

    def ping(self):
        return True

    def list_messages_full(self, **kwargs):
        self.last_args = kwargs
        return [
            {
                "id": 7,
                "source": "bettergi",
                "received_at": datetime(2026, 12, 18, 9, 1, 2),
                "method": "POST",
                "content_type": "application/json",
                "remote_ip": "192.168.1.20",
                "body": '{"msg":"已领取"}',
                "text_content": '{"msg":"已领取"}',
            }
        ]


def make_client(read_token=READ_TOKEN):
    settings = Settings(read_api_token=read_token, admin_password="x", session_secret="s" * 32)
    store = FakeApiStore()
    app = create_app(settings, store)
    return TestClient(app), store


def test_api_disabled_without_read_token():
    client, _ = make_client(read_token="")
    resp = client.get("/api/messages", params={"token": "anything"})
    assert resp.status_code == 503


def test_api_requires_valid_token():
    client, _ = make_client()
    assert client.get("/api/messages").status_code == 401
    assert client.get("/api/messages", params={"token": "wrong"}).status_code == 401


def test_api_query_with_params_and_filters():
    client, store = make_client()
    resp = client.get(
        "/api/messages",
        params={"token": READ_TOKEN, "source": "bettergi", "since": "2026-12-18T04:00:00", "keyword": "已领取", "limit": 999},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True and data["count"] == 1
    assert data["items"][0]["received_at"] == "2026-12-18 09:01:02"
    assert data["items"][0]["source"] == "bettergi"
    args = store.last_args
    assert args["source"] == "bettergi"
    assert args["keyword"] == "已领取"
    assert args["since"].isoformat() == "2026-12-18T04:00:00"
    assert args["limit"] == 500  # 上限截断


def test_api_header_token_and_invalid_time():
    client, _ = make_client()
    resp = client.get("/api/messages", headers={"X-Read-Token": READ_TOKEN}, params={"limit": 0})
    assert resp.status_code == 200
    resp2 = client.get("/api/messages", headers={"Authorization": f"Bearer {READ_TOKEN}"})
    assert resp2.status_code == 200
    bad = client.get("/api/messages", params={"token": READ_TOKEN, "since": "not-a-time"})
    assert bad.status_code == 400