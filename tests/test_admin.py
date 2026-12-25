from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.message_view import body_has_image, clean_summary, extract_images, extract_key_fields

SECRET = "s" * 32
PASSWORD = "admin-pass-123"


class FakeAdminStore:
    def __init__(self, titles=None, messages=None):
        self.titles = list(titles or [])
        self.messages = list(messages or [])
        self.next_id = max([m["id"] for m in self.messages], default=0) + 1
        self.settings: dict[str, str] = {}

    def get_setting(self, key, default=None):
        return self.settings.get(key, default)

    def set_setting(self, key, value, updated_by=None):
        self.settings[key] = value

    def ensure_schema(self):
        pass

    def close(self):
        pass

    def ping(self):
        return True

    def list_titles(self):
        return self.titles

    def list_messages(
        self,
        *,
        source=None,
        since=None,
        until=None,
        keyword=None,
        page=1,
        per_page=20,
        fields_by_source=None,
        image_fields_by_source=None,
    ):
        rows = self.messages
        if source:
            rows = [m for m in rows if m["source"] == source]
        if since:
            rows = [m for m in rows if m["received_at"] >= since]
        if until:
            rows = [m for m in rows if m["received_at"] <= until]
        if keyword:
            rows = [m for m in rows if keyword in (m.get("text_content") or "") or keyword in (m.get("body") or "")]
        rows = sorted(rows, key=lambda m: (m["received_at"], m["id"]), reverse=True)
        total = len(rows)
        start = (page - 1) * per_page
        page_rows = []
        for m in rows[start : start + per_page]:
            item = dict(m)
            summary = (m.get("text_content") or m.get("body") or "")[:200]
            item["summary"] = clean_summary(summary)
            image_fields = (image_fields_by_source or {}).get(m["source"]) or []
            if image_fields:
                images = extract_images(m.get("body") or "", image_fields)
                item["has_image"] = bool(images)
                item["image_items"] = [{"index": i, "field": img["field"]} for i, img in enumerate(images)]
            else:
                item["has_image"] = body_has_image(m.get("body") or "")
                item["image_items"] = [{"index": 0, "field": ""}] if item["has_image"] else []
            fields = (fields_by_source or {}).get(m["source"]) or []
            item["key_fields"] = extract_key_fields(m.get("body") or "", fields, max_len=160)
            page_rows.append(item)
        return page_rows, total

    def get_title(self, title):
        for t in self.titles:
            if t.get("title") == title:
                return t
        return None

    def get_message(self, message_id):
        for m in self.messages:
            if m["id"] == message_id:
                return m
        return None

    def delete_message(self, message_id):
        before = len(self.messages)
        self.messages = [m for m in self.messages if m["id"] != message_id]
        return before - len(self.messages)

    def cleanup_expired(self, retention_days, now=None):
        cutoff = (now or datetime.now()) - timedelta(days=retention_days)
        before = len(self.messages)
        self.messages = [m for m in self.messages if m["received_at"] >= cutoff]
        return before - len(self.messages)


def make_client(titles=None, messages=None, retention_days=30, **extra_settings):
    settings = Settings(
        admin_password=PASSWORD,
        admin_username="admin",
        session_secret=SECRET,
        retention_days=retention_days,
        **extra_settings,
    )
    store = FakeAdminStore(titles=titles, messages=messages)
    app = create_app(settings, store)
    return TestClient(app), store


def sample_messages():
    now = datetime.now()
    return [
        {
            "id": 1,
            "source": "bettergi",
            "received_at": now - timedelta(minutes=5),
            "method": "POST",
            "content_type": "application/json",
            "remote_ip": "192.168.1.20",
            "body": '{"title":"每日奖励","msg":"已领取"}',
            "text_content": '{"title":"每日奖励","msg":"已领取"}',
        },
        {
            "id": 2,
            "source": "uptime",
            "received_at": now - timedelta(days=2),
            "method": "POST",
            "content_type": "text/plain",
            "remote_ip": "192.168.1.30",
            "body": "service up",
            "text_content": "service up",
        },
    ]


def login(client: TestClient):
    resp = client.post("/admin/login", data={"username": "admin", "password": PASSWORD}, follow_redirects=False)
    assert resp.status_code == 303
    return resp


def test_admin_requires_login():
    client, _ = make_client()
    resp = client.get("/admin", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/admin/login")


def test_login_wrong_password():
    client, _ = make_client()
    resp = client.post("/admin/login", data={"username": "admin", "password": "wrong"})
    assert resp.status_code == 401
    assert "账号或密码不正确" in resp.text


def test_login_rate_limit_locks_after_failures():
    client, _ = make_client(login_max_attempts=3, login_lock_seconds=120)
    for _ in range(3):
        resp = client.post("/admin/login", data={"username": "admin", "password": "wrong"})
        assert resp.status_code == 401
    blocked = client.post("/admin/login", data={"username": "admin", "password": PASSWORD})
    assert blocked.status_code == 429
    assert "登录失败次数过多" in blocked.text
    assert int(blocked.headers["Retry-After"]) > 0


def test_login_rate_limiter_window_expires_and_resets():
    from app.web_auth import LoginRateLimiter

    now = [1000.0]
    limiter = LoginRateLimiter(2, 60, clock=lambda: now[0])
    assert limiter.retry_after("1.2.3.4") == 0
    limiter.record_failure("1.2.3.4")
    limiter.record_failure("1.2.3.4")
    assert limiter.retry_after("1.2.3.4") == 60
    now[0] += 30
    assert 25 <= limiter.retry_after("1.2.3.4") <= 30
    now[0] += 31
    assert limiter.retry_after("1.2.3.4") == 0
    limiter.record_failure("1.2.3.4")
    limiter.reset("1.2.3.4")
    assert limiter.retry_after("1.2.3.4") == 0


def test_login_cookie_secure_flag():
    client, _ = make_client(cookie_secure=True)
    resp = client.post(
        "/admin/login",
        data={"username": "admin", "password": PASSWORD},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "secure" in resp.headers["set-cookie"].lower()


def test_login_and_list_filter_detail_delete():
    client, store = make_client(titles=[{"id": 1, "title": "bettergi", "display_name": "BetterGI"}], messages=sample_messages())
    login(client)

    # 列表显示两条
    page = client.get("/admin")
    assert page.status_code == 200
    assert "bettergi" in page.text and "uptime" in page.text

    # 关键字筛选
    filtered = client.get("/admin", params={"keyword": "已领取"})
    assert "bettergi" in filtered.text and "service up" not in filtered.text

    # 来源筛选
    by_source = client.get("/admin", params={"source": "uptime"})
    assert "service up" in by_source.text
    assert "共 1 条" in by_source.text

    # 时间筛选：今天 4 点后只应有 1 条（若当前时间刚过 4 点，5 分钟前的记录仍在内）
    since = datetime.now().replace(hour=4, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")
    by_time = client.get("/admin", params={"since": since})
    assert by_time.status_code == 200

    # 详情
    detail = client.get("/admin/messages/1")
    assert detail.status_code == 200
    assert "每日奖励" in detail.text and "192.168.1.20" in detail.text

    # 删除：无 CSRF 403
    forbidden = client.post("/admin/messages/1/delete", data={"csrf_token": "bad"})
    assert forbidden.status_code == 403

    csrf = re.search(r'name="csrf_token" value="([^"]+)"', detail.text).group(1)
    deleted = client.post("/admin/messages/1/delete", data={"csrf_token": csrf}, follow_redirects=False)
    assert deleted.status_code == 303
    assert store.get_message(1) is None


def test_default_message_filters_applied_and_can_be_cleared():
    client, store = make_client(
        titles=[{"id": 1, "title": "bettergi", "display_name": "BetterGI"}],
        messages=sample_messages(),
    )
    login(client)
    page = client.get("/admin")
    assert "首页默认筛选" in page.text
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)

    # 保存默认只看 BetterGI
    saved = client.post(
        "/admin/defaults",
        data={
            "csrf_token": csrf,
            "default_source": "bettergi",
            "default_keyword": "",
            "default_preset": "all",
            "default_action": "save",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303 and saved.headers["location"] == "/admin?notice=defaults_saved"
    assert '"source": "bettergi"' in store.settings["message_filters"]

    home = client.get("/admin")
    assert "bettergi" in home.text and "service up" not in home.text
    assert "当前：会话：BetterGI" in home.text
    assert 'value="bettergi" selected' in home.text
    # 重置链接应带显式空筛选参数，避免又套回默认筛选
    assert "source=&amp;keyword=&amp;since=&amp;until=" in home.text

    # 显式空筛选查看全部消息
    all_page = client.get("/admin?source=&keyword=&since=&until=")
    assert "service up" in all_page.text and "共 2 条" in all_page.text

    # 默认带上时间范围（今天 4 点后）
    saved = client.post(
        "/admin/defaults",
        data={
            "csrf_token": csrf,
            "default_source": "",
            "default_keyword": "",
            "default_preset": "today",
            "default_action": "save",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    today_home = client.get("/admin")
    assert "今天 4 点后" in today_home.text
    assert '"preset": "today"' in store.settings["message_filters"]

    # 恢复全部消息
    cleared = client.post(
        "/admin/defaults",
        data={"csrf_token": csrf, "default_action": "clear"},
        follow_redirects=False,
    )
    assert cleared.status_code == 303
    cleared_home = client.get("/admin")
    assert "service up" in cleared_home.text and "当前：显示全部消息" in cleared_home.text


def test_cleanup_endpoint():
    client, store = make_client(messages=sample_messages(), retention_days=1)
    login(client)
    page = client.get("/admin")
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    resp = client.post("/admin/cleanup", data={"csrf_token": csrf}, follow_redirects=False)
    assert resp.status_code == 303
    assert "count=1" in resp.headers["location"]
    assert len(store.messages) == 1


def test_messages_page_has_refresh_and_auto_refresh_controls():
    client, _ = make_client(messages=sample_messages())
    login(client)
    page = client.get("/admin", params={"keyword": "已领取"})
    assert page.status_code == 200
    assert 'id="auto-refresh"' in page.text
    assert 'id="refresh-interval"' in page.text
    # 频率选项齐全，默认 10 秒
    for value in ("5", "10", "30", "60", "300"):
        assert f'value="{value}"' in page.text
    assert 'value="10" selected' in page.text
    # 手动刷新改为局部刷新按钮（保留当前筛选条件，不整页刷新）
    assert 'id="btn-refresh-now"' in page.text
    assert 'id="messages-panel"' in page.text
    # 局部刷新片段接口只返回消息区域
    frag = client.get("/admin", params={"keyword": "已领取", "fragment": "1"})
    assert frag.status_code == 200
    assert 'id="messages-panel"' in frag.text
    assert "<html" not in frag.text and "首页默认筛选" not in frag.text
    # 自动刷新控件在无消息时也显示（等待新消息）
    empty_page = client.get("/admin", params={"keyword": "不存在的关键字"})
    assert 'id="auto-refresh"' in empty_page.text


def test_logout_clears_session():
    client, _ = make_client()
    login(client)
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/admin").text).group(1)
    resp = client.post("/admin/logout", data={"csrf_token": csrf}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/login"
    again = client.get("/admin", follow_redirects=False)
    assert again.status_code == 303


def _image_message():
    import base64

    img_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 120
    b64 = base64.b64encode(img_bytes).decode("ascii")
    body = (
        '{"event":"group.start","result":0,"screenshot":"' + b64 + '","message":"done"}'
    )
    now = datetime.now()
    return {
        "id": 3,
        "source": "bettergi",
        "received_at": now,
        "method": "POST",
        "content_type": "application/json",
        "remote_ip": "192.168.1.20",
        "body": body,
        "text_content": body,
    }, img_bytes


def test_message_detail_and_endpoint_show_embedded_image():
    msg, img_bytes = _image_message()
    client, _ = make_client(titles=[{"id": 1, "title": "bettergi", "display_name": "BetterGI", "display_fields": []}], messages=[msg])
    login(client)

    page = client.get("/admin")
    assert 'class="msg-thumb"' in page.text
    assert "/admin/messages/3/images/0" in page.text
    assert "[图片/长数据]" in page.text  # 列表摘要不堆 base64

    detail = client.get("/admin/messages/3")
    assert detail.status_code == 200
    assert "内嵌图片（1）" in detail.text
    assert "/admin/messages/3/images/0" in detail.text
    assert "已省略图片数据" in detail.text
    assert img_bytes[:20].hex() not in detail.text
    assert "已在上方展示" in detail.text  # 原始内容里 base64 被替换

    img = client.get("/admin/messages/3/images/0")
    assert img.status_code == 200
    assert img.content == img_bytes
    assert img.headers["content-type"] == "image/jpeg"
    assert img.headers["x-content-type-options"] == "nosniff"

    assert client.get("/admin/messages/3/images/1").status_code == 404
    assert TestClient(client.app).get("/admin/messages/3/images/0").status_code == 401


def test_message_image_fields_show_multiple_images_together():
    import base64

    jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 120
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    jpeg_b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    png_uri = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
    body = json.dumps(
        {
            "screenshot": jpeg_b64,
            "extra": {"pic": png_uri},
            "ignored": jpeg_b64,
        }
    )
    now = datetime.now()
    messages = [
        {
            "id": 11,
            "source": "bettergi",
            "received_at": now,
            "method": "POST",
            "content_type": "application/json",
            "remote_ip": "192.168.1.20",
            "body": body,
            "text_content": body,
        }
    ]
    titles = [
        {
            "id": 1,
            "title": "bettergi",
            "display_name": "BetterGI",
            "display_fields": ["screenshot"],
            "image_fields": ["screenshot", "extra.pic"],
        }
    ]
    client, _ = make_client(titles=titles, messages=messages)
    login(client)

    page = client.get("/admin")
    assert page.status_code == 200
    assert "/admin/messages/11/images/0" in page.text
    assert "/admin/messages/11/images/1" in page.text
    assert "/admin/messages/11/images/2" not in page.text
    assert page.text.count('class="msg-thumb"') == 2
    # 图片字段被单独配置，关键字段里只保留关键字段（图片不会被当关键字段展示）
    assert "msg-fields" in page.text

    detail = client.get("/admin/messages/11")
    assert detail.status_code == 200
    assert "内嵌图片（2）" in detail.text
    assert "图片字段：screenshot、extra.pic" in detail.text
    assert "/admin/messages/11/images/0" in detail.text
    assert "/admin/messages/11/images/1" in detail.text

    first = client.get("/admin/messages/11/images/0")
    second = client.get("/admin/messages/11/images/1")
    assert first.status_code == 200 and first.content == jpeg_bytes
    assert second.status_code == 200 and second.content == png_bytes
    assert client.get("/admin/messages/11/images/2").status_code == 404

    # 只配置一个图片字段时，不会显示其他未配置字段里的图片
    titles[0]["image_fields"] = ["extra.pic"]
    page2 = client.get("/admin")
    assert "/admin/messages/11/images/0" in page2.text
    assert "/admin/messages/11/images/1" not in page2.text


def test_message_list_and_detail_show_key_fields_per_session():
    now = datetime.now()
    messages = [
        {
            "id": 10,
            "source": "bettergi",
            "received_at": now,
            "method": "POST",
            "content_type": "application/json",
            "remote_ip": "192.168.1.20",
            "body": json.dumps({"event": "group.start", "result": 0, "message": "已配置"}, ensure_ascii=False),
            "text_content": json.dumps({"event": "group.start", "result": 0, "message": "已配置"}, ensure_ascii=False),
        }
    ]
    titles = [
        {
            "id": 1,
            "title": "bettergi",
            "display_name": "BetterGI",
            "display_fields": ["event", "result", "message"],
        }
    ]
    client, _ = make_client(titles=titles, messages=messages)
    login(client)
    page = client.get("/admin")
    assert page.status_code == 200
    assert "msg-fields" in page.text
    assert "group.start" in page.text
    assert "已配置" in page.text
    detail = client.get("/admin/messages/10")
    assert "关键字段" in detail.text
    assert "group.start" in detail.text

    # 未配置关键字段的会话仍显示清理后的摘要
    titles[0]["display_fields"] = []
    page2 = client.get("/admin")
    assert "msg-fields" not in page2.text
    assert "group.start" in page2.text

    # 字段在消息中不存在时不会渲染关键字段行
    titles[0]["display_fields"] = ["not_exists"]
    page3 = client.get("/admin")
    assert "msg-fields" not in page3.text