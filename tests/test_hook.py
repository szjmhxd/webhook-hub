from __future__ import annotations

from datetime import datetime, timedelta
import time

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.security import compute_dynamic_token, compute_request_signature
from app.timeutil import TZ, now_tz


class FakeStore:
    def __init__(self, titles: dict[str, dict]):
        self.titles = titles
        self.messages: list[dict] = []
        self.fail_insert = False

    # 生命周期钩子
    def ensure_schema(self):
        pass

    def close(self):
        pass

    def ping(self):
        return True

    def get_title(self, title):
        return self.titles.get(title)

    def insert_message(self, **kwargs):
        if self.fail_insert:
            raise RuntimeError("db down")
        self.messages.append(kwargs)
        return len(self.messages)


def make_settings(**overrides) -> Settings:
    base = dict(max_body_bytes=1024, trust_proxy_headers=True, admin_password="x", session_secret="s" * 32)
    base.update(overrides)
    return Settings(**base)


def static_title(**overrides):
    row = {
        "id": 1,
        "title": "bettergi",
        "display_name": "BetterGI",
        "enabled": True,
        "token_mode": "static",
        "token": "a" * 43,
        "token_in_path": True,
        "token_in_header": False,
        "ip_policy": "none",
        "ip_list": None,
        "dynamic_rule": None,
    }
    row.update(overrides)
    return row


@pytest.fixture()
def client_factory():
    def _make(titles: dict[str, dict], **settings_kw):
        store = FakeStore(titles)
        app = create_app(make_settings(**settings_kw), store)
        return TestClient(app), store

    return _make


def test_static_token_in_path_success(client_factory):
    client, store = client_factory({"bettergi": static_title()})
    resp = client.post(f"/hook/bettergi/{'a' * 43}", json={"msg": "每日奖励 已领取", "tag": "[daily.reward]"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert len(store.messages) == 1
    msg = store.messages[0]
    assert msg["source"] == "bettergi"
    assert msg["method"] == "POST"
    assert "每日奖励" in msg["body"]
    assert "每日奖励" in msg["text_content"]
    assert msg["content_type"].startswith("application/json")


def test_wrong_or_missing_token_rejected(client_factory):
    client, store = client_factory({"bettergi": static_title()})
    assert client.post("/hook/bettergi/" + "b" * 43, json={}).status_code == 401
    assert client.post("/hook/bettergi", json={}).status_code == 401
    assert store.messages == []


def test_header_token(client_factory):
    row = static_title(token_in_path=False, token_in_header=True)
    client, store = client_factory({"bettergi": row})
    resp = client.post("/hook/bettergi", json={"a": 1}, headers={"X-Webhook-Token": "a" * 43})
    assert resp.status_code == 200
    # 不允许路径传 token 时，路径里的 token 不算
    resp2 = client.post(f"/hook/bettergi/{'a' * 43}", json={"a": 1})
    assert resp2.status_code == 401


def test_unknown_or_disabled_title(client_factory):
    titles = {"off": static_title(title="off", enabled=False)}
    client, store = client_factory(titles)
    assert client.post(f"/hook/nope/{'a' * 43}", json={}).status_code == 404
    assert client.post(f"/hook/off/{'a' * 43}", json={}).status_code == 404
    assert store.messages == []


def test_off_mode_allows_without_token(client_factory):
    row = static_title(token_mode="off")
    client, store = client_factory({"bettergi": row})
    assert client.post("/hook/bettergi", content=b"hello").status_code == 200
    assert store.messages[0]["text_content"] == "hello"


def test_optional_hmac_signature_and_replay_protection(client_factory):
    secret = "k" * 32
    row = static_title(signature_secret=secret, signature_window_seconds=300)
    client, store = client_factory({"bettergi": row})
    body = b'{"msg":"signed"}'
    ts = str(int(time.time()))
    sig = compute_request_signature(secret, ts, body)
    headers = {
        "Content-Type": "application/json",
        "X-Webhook-Timestamp": ts,
        "X-Webhook-Signature": "sha256=" + sig,
    }
    ok = client.post(f"/hook/bettergi/{'a' * 43}", content=body, headers=headers)
    assert ok.status_code == 200
    assert len(store.messages) == 1
    # 同一签名在窗口内重复提交 → 409 防重放
    replay = client.post(f"/hook/bettergi/{'a' * 43}", content=body, headers=headers)
    assert replay.status_code == 409
    assert replay.json()["error"] == "replayed request"
    # 缺少签名头 → 401
    missing = client.post(f"/hook/bettergi/{'a' * 43}", content=body)
    assert missing.status_code == 401
    # 时间戳过期 → 401
    old_ts = str(int(time.time()) - 1000)
    old_sig = compute_request_signature(secret, old_ts, body)
    old = client.post(
        f"/hook/bettergi/{'a' * 43}",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Timestamp": old_ts,
            "X-Webhook-Signature": old_sig,
        },
    )
    assert old.status_code == 401
    # 请求体被篡改 → 401
    tampered = client.post(
        f"/hook/bettergi/{'a' * 43}",
        content=b'{"msg":"tampered"}',
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Timestamp": ts,
            "X-Webhook-Signature": sig,
        },
    )
    assert tampered.status_code == 401
    assert len(store.messages) == 1


def test_static_title_without_signature_secret_still_works(client_factory):
    client, store = client_factory({"bettergi": static_title()})
    resp = client.post(f"/hook/bettergi/{'a' * 43}", content=b"plain body")
    assert resp.status_code == 200
    assert len(store.messages) == 1


def test_dynamic_token_valid_and_expired(client_factory):
    rule = {"algorithm": "HMAC-SHA256", "token_length": 32, "window": 0, "date_tz": "Asia/Shanghai"}
    row = static_title(token_mode="dynamic", token=None, dynamic_rule=rule)
    client, store = client_factory({"bettergi": row})
    current = compute_dynamic_token("bettergi", rule, now_tz())
    assert client.post(f"/hook/bettergi/{current}", json={"x": 1}).status_code == 200

    yesterday = now_tz() - timedelta(days=1)
    # 避开午夜切换瞬间的边界
    if yesterday.date() != now_tz().date():
        old = compute_dynamic_token("bettergi", rule, yesterday)
        assert old != current
        assert client.post(f"/hook/bettergi/{old}", json={"x": 1}).status_code == 401
    assert len(store.messages) == 1


def test_dynamic_token_deterministic_default_rule():
    when = datetime(2026, 12, 18, 9, 0, tzinfo=TZ)
    token = compute_dynamic_token("bettergi", None, when)
    assert len(token) == 32
    assert token == compute_dynamic_token("bettergi", {}, when)
    # 同一天不同时间结果相同；换了日期就不同
    assert compute_dynamic_token("bettergi", None, datetime(2026, 12, 18, 23, 59, tzinfo=TZ)) == token
    assert compute_dynamic_token("bettergi", None, datetime(2026, 12, 19, 0, 1, tzinfo=TZ)) != token
    # 不同标题结果不同
    assert compute_dynamic_token("other", None, when) != token


def test_dynamic_token_matches_reference_hmac():
    import hashlib
    import hmac as hmac_mod

    expected = hmac_mod.new(b"20261218", b"bettergi", hashlib.sha256).hexdigest()[:32]
    when = datetime(2026, 12, 18, 9, 0, tzinfo=TZ)
    assert compute_dynamic_token("bettergi", None, when) == expected


def test_ip_whitelist_and_blacklist(client_factory):
    row = static_title(ip_policy="whitelist", ip_list="192.168.1.0/24")
    client, store = client_factory({"bettergi": row})
    token = "a" * 43
    # TestClient 默认 peer 是 "testclient"，不是合法 IP → 白名单拒绝
    assert client.post(f"/hook/bettergi/{token}", json={}).status_code == 403
    # 信任 X-Forwarded-For 第一个 IP
    ok = client.post(f"/hook/bettergi/{token}", json={}, headers={"X-Forwarded-For": "192.168.1.50, 10.0.0.1"})
    assert ok.status_code == 200

    bad = static_title(title="bad", ip_policy="blacklist", ip_list="192.168.1.0/24")
    client2, store2 = client_factory({"bad": bad})
    assert client2.post(f"/hook/bad/{token}", json={}, headers={"X-Forwarded-For": "192.168.1.50"}).status_code == 403
    assert client2.post(f"/hook/bad/{token}", json={}, headers={"X-Forwarded-For": "10.0.0.8"}).status_code == 200


def test_untrusted_proxy_headers_ignored(client_factory):
    row = static_title(ip_policy="blacklist", ip_list="10.0.0.0/8")
    client, store = client_factory({"bettergi": row}, trust_proxy_headers=False)
    assert client.post(f"/hook/bettergi/{'a' * 43}", json={}, headers={"X-Forwarded-For": "10.0.0.8"}).status_code == 200


def test_body_too_large(client_factory):
    client, store = client_factory({"bettergi": static_title()}, max_body_bytes=10)
    resp = client.post(f"/hook/bettergi/{'a' * 43}", content=b"x" * 11)
    assert resp.status_code == 413
    assert store.messages == []


def test_form_urlencoded_text_extraction(client_factory):
    client, store = client_factory({"bettergi": static_title()})
    resp = client.post(
        f"/hook/bettergi/{'a' * 43}",
        content="title=%E6%AF%8F%E6%97%A5&msg=%E5%B7%B2%E9%A2%86%E5%8F%96".encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert resp.status_code == 200
    assert "title=每日" in store.messages[0]["text_content"]
    assert "msg=已领取" in store.messages[0]["text_content"]


def test_db_insert_failure_returns_500(client_factory):
    client, store = client_factory({"bettergi": static_title()})
    store.fail_insert = True
    resp = client.post(f"/hook/bettergi/{'a' * 43}", json={"a": 1})
    assert resp.status_code == 500
    assert resp.json()["ok"] is False