from __future__ import annotations

from datetime import datetime

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.security import compute_dynamic_token
from app.timeutil import now_tz

READ_TOKEN = "read-token-1234567890"


class FakeApiStore:
    def __init__(self, titles=None):
        self.titles = dict(titles or {})
        self.last_args = None

    def ensure_schema(self):
        pass

    def close(self):
        pass

    def ping(self):
        return True

    def get_title(self, title):
        return self.titles.get(title)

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


def make_client(read_token=READ_TOKEN, titles=None):
    settings = Settings(read_api_token=read_token, admin_password="x", session_secret="s" * 32)
    store = FakeApiStore(titles=titles)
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


def test_api_per_title_static_read_token():
    title_token = "title-static-read-token-1234567890"
    titles = {
        "bettergi": {
            "title": "bettergi",
            "read_token_mode": "static",
            "read_token": title_token,
            "read_dynamic_rule": None,
        }
    }
    # 全局 READ_API_TOKEN 未配置，仅靠标题独立静态查询 Token
    client, _ = make_client(read_token="", titles=titles)
    # 未指定 source 时无法用标题 Token 查询全量 → 未配置
    no_source = client.get("/api/messages", params={"token": title_token})
    assert no_source.status_code == 503
    # 指定 source + 正确 Token → 200
    ok = client.get("/api/messages", params={"token": title_token, "source": "bettergi"})
    assert ok.status_code == 200 and ok.json()["ok"] is True
    # 请求头方式也支持
    ok_hdr = client.get("/api/messages", headers={"X-Read-Token": title_token}, params={"source": "bettergi"})
    assert ok_hdr.status_code == 200
    # 错误 Token → 401
    assert client.get("/api/messages", params={"token": "wrong", "source": "bettergi"}).status_code == 401
    # 拿标题 Token 查其他来源 → 拒绝（全局未配置 → 503；若全局已配置则为 401）
    assert client.get("/api/messages", params={"token": title_token, "source": "other"}).status_code in (401, 503)


def test_api_per_title_dynamic_read_token():
    titles = {
        "bettergi": {
            "title": "bettergi",
            "read_token_mode": "dynamic",
            "read_token": None,
            "read_dynamic_rule": None,  # 默认规则：明文=标题，密钥=UTC+8 日期 YYYYMMDD，HMAC-SHA256 前 32 位
        }
    }
    client, _ = make_client(read_token="", titles=titles)
    token = compute_dynamic_token("bettergi", None, now_tz())
    ok = client.get("/api/messages", headers={"Authorization": f"Bearer {token}"}, params={"source": "bettergi"})
    assert ok.status_code == 200 and ok.json()["ok"] is True
    assert client.get("/api/messages", params={"token": "0" * 32, "source": "bettergi"}).status_code == 401


def test_api_global_token_still_queries_any_source():
    title_token = "title-static-read-token-1234567890"
    titles = {
        "bettergi": {
            "title": "bettergi",
            "read_token_mode": "static",
            "read_token": title_token,
            "read_dynamic_rule": None,
        }
    }
    client, _ = make_client(titles=titles)
    assert client.get("/api/messages", params={"token": READ_TOKEN, "source": "bettergi"}).status_code == 200
    assert client.get("/api/messages", params={"token": READ_TOKEN}).status_code == 200