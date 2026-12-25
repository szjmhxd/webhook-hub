from __future__ import annotations

import re

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.security import compute_dynamic_token
from app.timeutil import now_tz

SECRET = "s" * 32
PASSWORD = "admin-pass-123"


class FakeTitleStore:
    def __init__(self, titles=None):
        self.titles = list(titles or [])
        self._next_id = max([t["id"] for t in self.titles], default=0) + 1

    def ensure_schema(self):
        pass

    def close(self):
        pass

    def ping(self):
        return True

    def list_titles(self):
        return [dict(t) for t in self.titles]

    def get_title_by_id(self, title_id):
        for t in self.titles:
            if t["id"] == title_id:
                return dict(t)
        return None

    def create_title(self, data):
        row = dict(data)
        row["id"] = self._next_id
        self._next_id += 1
        self.titles.append(row)
        return row["id"]

    def update_title(self, title_id, data):
        for i, t in enumerate(self.titles):
            if t["id"] == title_id:
                new = dict(data)
                new["id"] = title_id
                self.titles[i] = new
                return

    def delete_title(self, title_id):
        self.titles = [t for t in self.titles if t["id"] != title_id]


def make_client(titles=None):
    settings = Settings(admin_password=PASSWORD, admin_username="admin", session_secret=SECRET)
    store = FakeTitleStore(titles)
    app = create_app(settings, store)
    return TestClient(app), store


def login(client):
    resp = client.post("/admin/login", data={"username": "admin", "password": PASSWORD}, follow_redirects=False)
    assert resp.status_code == 303


def csrf_from(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def create_static_title(client, **overrides):
    page = client.get("/admin/titles/new")
    data = {
        "csrf_token": csrf_from(page.text),
        "title": "bettergi",
        "display_name": "BetterGI 每日奖励",
        "enabled": "1",
        "token_mode": "static",
        "token": "",
        "token_in_path": "1",
        "token_in_header": "0",
        "ip_policy": "none",
        "ip_list": "",
    }
    data.update(overrides)
    return client.post("/admin/titles/new", data=data, follow_redirects=False)


def test_titles_require_login():
    client, _ = make_client()
    resp = client.get("/admin/titles", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/admin/login")


def test_create_static_title_auto_generates_token():
    client, store = make_client()
    login(client)
    resp = create_static_title(client)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/titles?notice=created"
    assert len(store.titles) == 1
    row = store.titles[0]
    assert row["title"] == "bettergi"
    assert row["token_mode"] == "static"
    assert len(row["token"]) >= 32
    assert row["enabled"] is True
    # 列表页出现脱敏 Token 与脱敏 URL，完整 Token 不出现在页面源码中
    page = client.get("/admin/titles")
    assert "BetterGI 每日奖励" in page.text
    assert row["token"][:4] in page.text and row["token"] not in page.text
    assert f"/hook/bettergi/{row['token'][:4]}" in page.text
    assert f'data-copy-url="{row["id"]}"' in page.text
    # 会话卡片提供按会话筛选消息与跳转定时任务的入口
    assert 'href="/admin?source=bettergi"' in page.text
    assert 'href="/admin/tasks?source=bettergi"' in page.text


def test_create_duplicate_or_invalid_title_rejected():
    client, store = make_client(titles=[{"id": 1, "title": "bettergi", "display_name": "", "enabled": True,
                                          "token_mode": "static", "token": "x" * 40, "token_in_path": True,
                                          "token_in_header": False, "ip_policy": "none", "ip_list": None,
                                          "dynamic_rule": None}])
    login(client)
    dup = create_static_title(client)
    assert dup.status_code == 400
    assert "已存在" in dup.text
    bad = create_static_title(client, title="空间/不允许")
    assert bad.status_code == 400
    assert "只能包含字母" in bad.text
    assert len(store.titles) == 1


def test_static_token_validation_and_delivery_required():
    client, _ = make_client()
    login(client)
    short = create_static_title(client, token="short")
    assert short.status_code == 400
    assert "至少 16 位" in short.text
    no_delivery = create_static_title(client, token="", token_in_path="", token_in_header="")
    assert no_delivery.status_code == 400
    assert "传递方式" in no_delivery.text


def test_ip_policy_validation():
    client, _ = make_client()
    login(client)
    empty_whitelist = create_static_title(client, ip_policy="whitelist", ip_list="")
    assert empty_whitelist.status_code == 400
    assert "白名单" in empty_whitelist.text
    bad_ip = create_static_title(client, ip_policy="whitelist", ip_list="192.168.1.0/24\nnot-an-ip")
    assert bad_ip.status_code == 400
    assert "not-an-ip" in bad_ip.text


def test_create_dynamic_title_and_preview_matches_rule():
    client, store = make_client()
    login(client)
    resp = create_static_title(
        client,
        token_mode="dynamic",
        token="",
        token_in_path="0",
        token_in_header="1",
        algorithm="HMAC-SHA256",
        token_length="32",
        window="0",
        date_tz="Asia/Shanghai",
        date_format="YYYYMMDD",
    )
    assert resp.status_code == 303
    row = store.titles[0]
    assert row["token_mode"] == "dynamic"
    assert row["token"] is None
    assert row["dynamic_rule"]["algorithm"] == "HMAC-SHA256"
    assert row["token_in_header"] is True and row["token_in_path"] is False

    page = client.get("/admin/titles")
    expected = compute_dynamic_token("bettergi", row["dynamic_rule"], now_tz())
    assert expected in page.text
    # 只允许请求头传 Token 时，URL 里不带 token
    assert "/hook/bettergi" in page.text
    assert f"/hook/bettergi/{expected}" not in page.text


def test_edit_keeps_token_when_blank_and_rotates_when_provided():
    client, store = make_client(titles=[{"id": 1, "title": "bettergi", "display_name": "", "enabled": True,
                                          "token_mode": "static", "token": "a" * 40, "token_in_path": True,
                                          "token_in_header": False, "ip_policy": "none", "ip_list": None,
                                          "dynamic_rule": None}])
    login(client)
    edit = client.get("/admin/titles/1/edit")
    assert edit.status_code == 200
    assert "a" * 40 not in edit.text  # 默认脱敏
    assert "aaaa••••••••aaaa" in edit.text

    keep = client.post("/admin/titles/1/edit", data={
        "csrf_token": csrf_from(edit.text), "title": "bettergi", "display_name": "新名字", "enabled": "1",
        "token_mode": "static", "token": "", "token_in_path": "1", "ip_policy": "none",
    }, follow_redirects=False)
    assert keep.status_code == 303
    assert store.titles[0]["token"] == "a" * 40
    assert store.titles[0]["display_name"] == "新名字"

    rotated = client.post("/admin/titles/1/edit", data={
        "csrf_token": csrf_from(edit.text), "title": "bettergi", "display_name": "新名字", "enabled": "1",
        "token_mode": "static", "token": "b" * 40, "token_in_path": "1", "ip_policy": "none",
    }, follow_redirects=False)
    assert rotated.status_code == 303
    assert store.titles[0]["token"] == "b" * 40


def test_reveal_token_and_generate_token_api():
    client, _ = make_client(titles=[{"id": 1, "title": "bettergi", "display_name": "", "enabled": True,
                                       "token_mode": "static", "token": "a" * 40, "token_in_path": True,
                                       "token_in_header": False, "ip_policy": "none", "ip_list": None,
                                       "dynamic_rule": None}])
    # 未登录 401
    assert client.get("/admin/titles/generate-token").status_code == 401
    assert client.get("/admin/titles/1/reveal-token").status_code == 401
    login(client)
    gen = client.get("/admin/titles/generate-token")
    assert gen.status_code == 200 and len(gen.json()["token"]) >= 32
    reveal = client.get("/admin/titles/1/reveal-token")
    assert reveal.status_code == 200 and reveal.json()["token"] == "a" * 40


def test_toggle_and_delete_title():
    client, store = make_client(titles=[{"id": 1, "title": "bettergi", "display_name": "", "enabled": True,
                                          "token_mode": "static", "token": "a" * 40, "token_in_path": True,
                                          "token_in_header": False, "ip_policy": "none", "ip_list": None,
                                          "dynamic_rule": None}])
    login(client)
    page = client.get("/admin/titles")
    csrf = csrf_from(page.text)
    toggled = client.post("/admin/titles/1/toggle", data={"csrf_token": csrf}, follow_redirects=False)
    assert toggled.status_code == 303
    assert store.titles[0]["enabled"] is False

    bad = client.post("/admin/titles/1/delete", data={"csrf_token": "bad"})
    assert bad.status_code == 403

    deleted = client.post("/admin/titles/1/delete", data={"csrf_token": csrf}, follow_redirects=False)
    assert deleted.status_code == 303
    assert store.titles == []


def test_off_mode_needs_no_delivery_method():
    client, store = make_client()
    login(client)
    resp = create_static_title(client, token_mode="off", token="", token_in_path="", token_in_header="")
    assert resp.status_code == 303
    assert store.titles[0]["token_mode"] == "off"


def test_title_retention_per_title_settings():
    client, store = make_client()
    login(client)

    # 默认跟随全局 → retention_days 为 None
    resp = create_static_title(client, title="global-one")
    assert resp.status_code == 303
    assert store.titles[0]["retention_days"] is None
    page = client.get("/admin/titles")
    assert "保留：全局 30 天" in page.text

    # 自定义 7 天
    resp = create_static_title(client, title="custom-one", retention_mode="custom", retention_days="7")
    assert resp.status_code == 303
    assert store.titles[1]["retention_days"] == 7
    assert "保留：7 天" in client.get("/admin/titles").text

    # 永久保留 → 0
    resp = create_static_title(client, title="forever-one", retention_mode="forever", retention_days="")
    assert resp.status_code == 303
    assert store.titles[2]["retention_days"] == 0
    assert "保留：永久" in client.get("/admin/titles").text

    # 非法天数
    bad = create_static_title(client, title="bad-days", retention_mode="custom", retention_days="0")
    assert bad.status_code == 400
    assert "1~3650" in bad.text
    bad2 = create_static_title(client, title="bad-days", retention_mode="custom", retention_days="abc")
    assert bad2.status_code == 400
    assert "1~3650" in bad2.text
    assert len(store.titles) == 3

    # 编辑页回填：custom 选中且天数正确
    edit_page = client.get(f"/admin/titles/{store.titles[1]['id']}/edit")
    assert edit_page.status_code == 200
    assert 'value="custom" checked' in edit_page.text
    assert 'value="7"' in edit_page.text
    # 编辑为永久保留
    updated = client.post(
        f"/admin/titles/{store.titles[1]['id']}/edit",
        data={
            "csrf_token": csrf_from(edit_page.text),
            "title": "custom-one",
            "display_name": "",
            "enabled": "1",
            "token_mode": "off",
            "token_in_path": "",
            "token_in_header": "",
            "ip_policy": "none",
            "retention_mode": "forever",
        },
        follow_redirects=False,
    )
    assert updated.status_code == 303
    assert store.titles[1]["retention_days"] == 0


def test_title_read_token_modes():
    client, store = make_client()
    login(client)

    # 默认跟随全局
    resp = create_static_title(client, title="read-global")
    assert resp.status_code == 303
    assert store.titles[0]["read_token_mode"] == "global"
    assert store.titles[0]["read_token"] is None
    assert "查询：仅全局 Token" in client.get("/admin/titles").text

    # 独立静态查询 Token：留空自动生成
    resp = create_static_title(client, title="read-static", read_token_mode="static", read_token="")
    assert resp.status_code == 303
    row = store.titles[1]
    assert row["read_token_mode"] == "static"
    assert len(row["read_token"]) >= 32
    page = client.get("/admin/titles")
    assert "查询：独立静态" in page.text
    assert row["read_token"] not in page.text  # 列表页脱敏
    reveal = client.get(f"/admin/titles/{row['id']}/reveal-read-token")
    assert reveal.status_code == 200 and reveal.json()["token"] == row["read_token"]

    # 独立动态查询 Token：默认规则
    resp = create_static_title(
        client,
        title="read-dynamic",
        read_token_mode="dynamic",
        read_clear_text="",
        read_date_tz="Asia/Shanghai",
        read_date_format="YYYYMMDD",
        read_algorithm="HMAC-SHA256",
        read_token_length="32",
        read_window="1",
    )
    assert resp.status_code == 303
    drow = store.titles[2]
    assert drow["read_token_mode"] == "dynamic"
    assert drow["read_token"] is None
    assert drow["read_dynamic_rule"]["algorithm"] == "HMAC-SHA256"
    page = client.get("/admin/titles")
    assert "查询：独立动态" in page.text
    expected = compute_dynamic_token("read-dynamic", drow["read_dynamic_rule"], now_tz())
    assert expected in page.text

    # 静态查询 Token 太短被拒绝
    bad = create_static_title(client, title="read-bad", read_token_mode="static", read_token="short")
    assert bad.status_code == 400
    assert "查询 Token 至少 16 位" in bad.text
    assert len(store.titles) == 3

    # 未登录不能读取独立查询 Token
    anon = TestClient(client.app)
    assert anon.get(f"/admin/titles/{row['id']}/reveal-read-token").status_code == 401


def test_title_image_fields_settings():
    client, store = make_client()
    login(client)

    resp = create_static_title(client, title="pics", image_fields="screenshot, extra.pic ，screenshot")
    assert resp.status_code == 303
    assert store.titles[0]["image_fields"] == ["screenshot", "extra.pic"]
    page = client.get("/admin/titles")
    assert "图片字段：screenshot、extra.pic" in page.text
    edit = client.get(f"/admin/titles/{store.titles[0]['id']}/edit")
    assert 'value="screenshot, extra.pic"' in edit.text

    bad = create_static_title(client, title="bad-pic", image_fields="screenshot, bad field")
    assert bad.status_code == 400
    assert "图片字段" in bad.text and "格式无效" in bad.text
    too_many = create_static_title(client, title="too-many-pic", image_fields=", ".join(f"p{i}" for i in range(13)))
    assert too_many.status_code == 400
    assert "图片字段最多填写 12 个" in too_many.text
    assert len(store.titles) == 1


def test_title_display_fields_settings():
    client, store = make_client()
    login(client)

    # 默认不展示关键字段
    resp = create_static_title(client, title="plain")
    assert resp.status_code == 303
    assert store.titles[0]["display_fields"] == []

    # 保存逗号分隔的字段路径，自动去重
    resp = create_static_title(client, title="with-fields", display_fields="event, result，message, event")
    assert resp.status_code == 303
    assert store.titles[1]["display_fields"] == ["event", "result", "message"]
    page = client.get("/admin/titles")
    assert "关键字段：event、result、message" in page.text

    # 编辑页回填关键字段
    edit = client.get(f"/admin/titles/{store.titles[1]['id']}/edit")
    assert edit.status_code == 200
    assert 'value="event, result, message"' in edit.text

    # 支持嵌套路径和 $ 前缀
    resp = create_static_title(client, title="nested", display_fields="$.data.title, items.0.name")
    assert resp.status_code == 303
    assert store.titles[2]["display_fields"] == ["data.title", "items.0.name"]

    # 非法字段名或数量超限被拒绝
    bad = create_static_title(client, title="bad-field", display_fields="event, bad field/name")
    assert bad.status_code == 400
    assert "格式无效" in bad.text
    too_many = create_static_title(client, title="too-many", display_fields=", ".join(f"f{i}" for i in range(13)))
    assert too_many.status_code == 400
    assert "最多填写 12 个" in too_many.text
    assert len(store.titles) == 3


def test_title_optional_signature_settings():
    client, store = make_client()
    login(client)

    # 默认不启用签名，兼容 BetterGI 这类只能填静态 URL 的发送端
    resp = create_static_title(client, title="plain")
    assert resp.status_code == 303
    assert store.titles[0]["signature_secret"] is None
    assert store.titles[0]["signature_window_seconds"] == 300

    # 启用但未填密钥 → 400
    bad = create_static_title(client, title="bad-sig", signature_enabled="1", signature_secret="")
    assert bad.status_code == 400
    assert "启用请求签名校验时" in bad.text

    # 密钥过短 → 400
    short = create_static_title(client, title="short-sig", signature_enabled="1", signature_secret="short")
    assert short.status_code == 400
    assert "16~128 位" in short.text

    # 正常创建
    secret = "k" * 32
    ok = create_static_title(
        client,
        title="signed",
        signature_enabled="1",
        signature_secret=secret,
        signature_window_seconds="600",
    )
    assert ok.status_code == 303
    row = store.titles[-1]
    assert row["signature_secret"] == secret
    assert row["signature_window_seconds"] == 600
    edit = client.get(f"/admin/titles/{row['id']}/edit")
    assert "启用请求签名校验" in edit.text
    assert secret not in edit.text  # 页面不明文展示密钥
    assert "kkkk••••••••kkkk" in edit.text

    # 编辑时留空密钥保持原值
    kept = client.post(
        f"/admin/titles/{row['id']}/edit",
        data={
            "csrf_token": csrf_from(edit.text),
            "title": "signed",
            "display_name": "",
            "enabled": "1",
            "token_mode": "static",
            "token": "",
            "token_in_path": "1",
            "ip_policy": "none",
            "signature_enabled": "1",
            "signature_secret": "",
            "signature_window_seconds": "300",
        },
        follow_redirects=False,
    )
    assert kept.status_code == 303
    assert store.titles[-1]["signature_secret"] == secret
    assert store.titles[-1]["signature_window_seconds"] == 300

    # 关闭开关会清除密钥
    disabled = client.post(
        f"/admin/titles/{row['id']}/edit",
        data={
            "csrf_token": csrf_from(edit.text),
            "title": "signed",
            "display_name": "",
            "enabled": "1",
            "token_mode": "static",
            "token": "",
            "token_in_path": "1",
            "ip_policy": "none",
        },
        follow_redirects=False,
    )
    assert disabled.status_code == 303
    assert store.titles[-1]["signature_secret"] is None