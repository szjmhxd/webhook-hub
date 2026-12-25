from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from app.agent_auth import generate_agent_api_key, hash_agent_api_key
from app.config import Settings
from app.main import create_app

SECRET = "s" * 32
PASSWORD = "admin-pass-123"


def _title_row(data: dict, row_id: int, now: datetime) -> dict:
    row = {
        "id": row_id,
        "title": data.get("title"),
        "display_name": data.get("display_name") or "",
        "enabled": bool(data.get("enabled", True)),
        "token_mode": data.get("token_mode") or "static",
        "token": data.get("token"),
        "token_in_path": bool(data.get("token_in_path", True)),
        "token_in_header": bool(data.get("token_in_header", False)),
        "ip_policy": data.get("ip_policy") or "none",
        "ip_list": data.get("ip_list") or "",
        "dynamic_rule": data.get("dynamic_rule"),
        "retention_days": data.get("retention_days"),
        "read_token_mode": data.get("read_token_mode") or "global",
        "read_token": data.get("read_token"),
        "read_dynamic_rule": data.get("read_dynamic_rule"),
        "display_fields": list(data.get("display_fields") or []),
        "image_fields": list(data.get("image_fields") or []),
        "signature_secret": data.get("signature_secret"),
        "signature_window_seconds": int(data.get("signature_window_seconds") or 300),
        "created_at": now,
        "updated_at": now,
    }
    return row


def _task_row(data: dict, row_id: int, now: datetime, existing: dict | None = None) -> dict:
    row = {
        "id": row_id,
        "title": data.get("title"),
        "name": data.get("name"),
        "enabled": bool(data.get("enabled", True)),
        "cron_expr": data.get("cron_expr"),
        "scope_type": data.get("scope_type") or "today",
        "day_start_hour": int(data.get("day_start_hour") if data.get("day_start_hour") is not None else 4),
        "scope_hours": int(data.get("scope_hours") if data.get("scope_hours") is not None else 24),
        "scope_minutes": data.get("scope_minutes"),
        "condition_logic": data.get("condition_logic") or "all",
        "conditions": list(data.get("conditions") or []),
        "notify_when": data.get("notify_when") or "matched",
        "notifiers": [{"type": n["type"], "config": dict(n.get("config") or {})} for n in data.get("notifiers") or []],
        "last_run_at": (existing or {}).get("last_run_at"),
        "last_status": (existing or {}).get("last_status"),
        "last_message": (existing or {}).get("last_message"),
        "created_at": (existing or {}).get("created_at") or now,
        "updated_at": now,
    }
    return row


class FakeAgentStore:
    def __init__(self):
        self.titles: list[dict] = []
        self.tasks: list[dict] = []
        self.logs: list[dict] = []
        self.messages: list[dict] = []
        self.keys: list[dict] = []
        self._title_seq = 0
        self._task_seq = 0
        self._key_seq = 0
        self._log_seq = 0

    def ensure_schema(self):
        pass

    def close(self):
        pass

    def ping(self):
        return True

    # ---- titles ----
    def list_titles(self):
        return [dict(t) for t in self.titles]

    def get_title(self, title):
        for t in self.titles:
            if t["title"] == title:
                return dict(t)
        return None

    def get_title_by_id(self, title_id):
        for t in self.titles:
            if t["id"] == title_id:
                return dict(t)
        return None

    def create_title(self, data):
        self._title_seq += 1
        row = _title_row(data, self._title_seq, datetime.now())
        self.titles.append(row)
        return row["id"]

    def update_title(self, title_id, data):
        now = datetime.now()
        for idx, row in enumerate(self.titles):
            if row["id"] == title_id:
                self.titles[idx] = _title_row(data, title_id, now)
                return
        raise KeyError(title_id)

    def delete_title(self, title_id):
        row = self.get_title_by_id(title_id)
        if not row:
            return
        task_ids = {t["id"] for t in self.tasks if t["title"] == row["title"]}
        self.tasks = [t for t in self.tasks if t["id"] not in task_ids]
        self.logs = [l for l in self.logs if l["task_id"] not in task_ids]
        self.titles = [t for t in self.titles if t["id"] != title_id]

    # ---- tasks ----
    def list_tasks(self, title=None, enabled_only=False):
        rows = [dict(t) for t in self.tasks]
        if title:
            rows = [t for t in rows if t["title"] == title]
        if enabled_only:
            rows = [t for t in rows if t["enabled"]]
        return rows

    def get_task(self, task_id):
        for t in self.tasks:
            if t["id"] == task_id:
                return dict(t)
        return None

    def create_task(self, data):
        self._task_seq += 1
        row = _task_row(data, self._task_seq, datetime.now())
        self.tasks.append(row)
        return row["id"]

    def update_task(self, task_id, data):
        now = datetime.now()
        for idx, row in enumerate(self.tasks):
            if row["id"] == task_id:
                self.tasks[idx] = _task_row(data, task_id, now, existing=row)
                return
        raise KeyError(task_id)

    def delete_task(self, task_id):
        self.tasks = [t for t in self.tasks if t["id"] != task_id]
        self.logs = [l for l in self.logs if l["task_id"] != task_id]

    def record_task_run(self, task_id, *, ran_at, status, message, title="", task_name="", trigger="schedule"):
        self._log_seq += 1
        self.logs.append(
            {
                "id": self._log_seq,
                "task_id": task_id,
                "ran_at": ran_at,
                "status": status,
                "message": message,
                "title": title,
                "task_name": task_name,
                "trigger": trigger,
            }
        )
        for row in self.tasks:
            if row["id"] == task_id:
                row["last_run_at"] = ran_at
                row["last_status"] = status
                row["last_message"] = message
                break

    def list_task_run_logs(self, task_id, *, status=None, page=1, per_page=20):
        rows = [l for l in self.logs if l["task_id"] == task_id]
        if status:
            rows = [l for l in rows if l["status"] == status]
        rows.sort(key=lambda l: (l["ran_at"], l["id"]), reverse=True)
        total = len(rows)
        start = (page - 1) * per_page
        return rows[start : start + per_page], total

    # ---- messages ----
    def list_messages_full(self, *, source=None, since=None, until=None, keyword=None, limit=100):
        rows = list(self.messages)
        if source:
            rows = [m for m in rows if m["source"] == source]
        if since:
            rows = [m for m in rows if m["received_at"] >= since]
        if until:
            rows = [m for m in rows if m["received_at"] <= until]
        if keyword:
            rows = [
                m
                for m in rows
                if keyword in (m.get("text_content") or "") or keyword in (m.get("body") or "")
            ]
        rows.sort(key=lambda m: (m["received_at"], m["id"]), reverse=True)
        return rows[:limit]

    # ---- agent keys ----
    def create_agent_api_key(self, *, name, key_prefix, key_hash, scopes, expires_at, created_by=None):
        self._key_seq += 1
        self.keys.append(
            {
                "id": self._key_seq,
                "name": name,
                "key_prefix": key_prefix,
                "key_hash": key_hash,
                "scopes": list(scopes),
                "expires_at": expires_at,
                "created_at": datetime.now(),
                "created_by": created_by,
                "last_used_at": None,
                "last_used_ip": None,
                "revoked_at": None,
            }
        )
        return self._key_seq

    def list_agent_api_keys(self):
        return sorted([dict(k) for k in self.keys], key=lambda k: k["id"], reverse=True)

    def get_agent_api_key_by_hash(self, key_hash):
        for k in self.keys:
            if k["key_hash"] == key_hash:
                return dict(k)
        return None

    def touch_agent_api_key(self, key_id, used_at, ip=None):
        for k in self.keys:
            if k["id"] == key_id:
                k["last_used_at"] = used_at
                k["last_used_ip"] = ip
                return

    def revoke_agent_api_key(self, key_id):
        for k in self.keys:
            if k["id"] == key_id and not k["revoked_at"]:
                k["revoked_at"] = datetime.now()
                return True
        return False


def make_client():
    settings = Settings(
        admin_password=PASSWORD,
        admin_username="admin",
        session_secret=SECRET,
        retention_days=30,
        notify_retry_attempts=1,
        notify_retry_delay_ms=0,
    )
    store = FakeAgentStore()
    app = create_app(settings, store)
    return TestClient(app), store


def _issue_key(store, scopes, ttl_minutes=30, expired=False):
    key, prefix, key_hash = generate_agent_api_key()
    expires_at = datetime.now() + timedelta(minutes=(-1 if expired else ttl_minutes))
    store.create_agent_api_key(
        name="测试 Agent",
        key_prefix=prefix,
        key_hash=key_hash,
        scopes=scopes,
        expires_at=expires_at,
        created_by="admin",
    )
    return key


def _headers(key):
    return {"Authorization": f"Bearer {key}"}


def _csrf_from(html: str) -> str:
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert match, "csrf token not found"
    return match.group(1)


def test_admin_agent_key_page_create_and_revoke():
    client, store = make_client()
    assert client.get("/admin/agent-keys", follow_redirects=False).status_code == 303

    resp = client.post("/admin/login", data={"username": "admin", "password": PASSWORD}, follow_redirects=False)
    assert resp.status_code == 303
    page = client.get("/admin/agent-keys")
    assert page.status_code == 200
    assert "生成临时 Key" in page.text
    assert "接入密钥" in page.text
    csrf = _csrf_from(page.text)

    created = client.post(
        "/admin/agent-keys",
        data={
            "csrf_token": csrf,
            "name": "BetterGI 配置",
            "ttl_minutes": "15",
            "scopes": ["sessions:read", "sessions:write", "tasks:read"],
        },
    )
    assert created.status_code == 200
    match = re.search(r'id="new-agent-key"[^>]*value="(whk_[a-f0-9]{8}_[A-Za-z0-9_-]+)"', created.text)
    assert match, "one-time key not shown"
    plaintext = match.group(1)
    assert len(store.keys) == 1
    row = store.keys[0]
    assert row["scopes"] == ["sessions:read", "sessions:write", "tasks:read"]
    assert row["key_hash"] == hashlib.sha256(plaintext.encode()).hexdigest()
    assert plaintext not in json.dumps(store.keys, default=str)
    assert row["key_prefix"] == plaintext.split("_")[1]
    assert abs((row["expires_at"] - datetime.now()).total_seconds() - 15 * 60) < 10

    # 列表页不再出现明文
    listed = client.get("/admin/agent-keys")
    assert listed.status_code == 200
    assert plaintext not in listed.text
    assert "whk_" + row["key_prefix"] + "_…" in listed.text
    assert "有效" in listed.text

    # 参数校验
    bad_ttl = client.post(
        "/admin/agent-keys",
        data={"csrf_token": csrf, "name": "x", "ttl_minutes": "0", "scopes": ["tasks:read"]},
    )
    assert bad_ttl.status_code == 400
    assert "有效期需在" in bad_ttl.text
    bad_scopes = client.post(
        "/admin/agent-keys",
        data={"csrf_token": csrf, "name": "x", "ttl_minutes": "10", "scopes": []},
    )
    assert bad_scopes.status_code == 400
    assert "至少勾选一项权限" in bad_scopes.text
    assert len(store.keys) == 1

    # 生成的 Key 可访问 API；吊销后立即 401
    me = client.get("/api/agent/me", headers=_headers(plaintext))
    assert me.status_code == 200
    assert me.json()["key"]["name"] == "BetterGI 配置"
    assert me.json()["key"]["scopes"] == ["sessions:read", "sessions:write", "tasks:read"]

    revoked = client.post(f"/admin/agent-keys/{row['id']}/revoke", data={"csrf_token": csrf}, follow_redirects=False)
    assert revoked.status_code == 303
    assert revoked.headers["location"] == "/admin/agent-keys?revoked=1"
    assert store.keys[0]["revoked_at"] is not None
    after = client.get("/api/agent/me", headers=_headers(plaintext))
    assert after.status_code == 401
    assert after.json()["error"] == "api key revoked"


def test_agent_auth_missing_invalid_expired_revoked_and_scopes():
    client, store = make_client()
    assert client.get("/api/agent/me").status_code == 401
    bad = client.get("/api/agent/me", headers={"X-API-Key": "whk_nope"})
    assert bad.status_code == 401
    assert bad.json()["error"] == "invalid api key"

    expired = _issue_key(store, ["sessions:read"], expired=True)
    expired_resp = client.get("/api/agent/sessions", headers=_headers(expired))
    assert expired_resp.status_code == 401
    assert expired_resp.json()["error"] == "api key expired"

    key = _issue_key(store, ["sessions:read"])
    read_only = client.get("/api/agent/sessions", headers=_headers(key))
    assert read_only.status_code == 200
    assert read_only.json()["sessions"] == []
    assert store.keys[-1]["last_used_at"] is not None

    forbidden = client.post("/api/agent/sessions", json={"session": "x"}, headers=_headers(key))
    assert forbidden.status_code == 403
    assert forbidden.json()["required_scope"] == "sessions:write"
    forbidden_tasks = client.get("/api/agent/tasks", headers=_headers(key))
    assert forbidden_tasks.status_code == 403
    assert forbidden_tasks.json()["required_scope"] == "tasks:read"

    # X-API-Key 也支持
    by_header = client.get("/api/agent/me", headers={"X-API-Key": key})
    assert by_header.status_code == 200

    meta = client.get("/api/agent/meta", headers=_headers(key))
    assert meta.status_code == 200
    data = meta.json()
    assert "email" in data["channels"] and "smtp_password" in data["channels"]["email"]["secret_fields"]
    assert "keyword" in data["condition_types"]
    assert any(item["scope"] == "tasks:write" for item in data["scopes"])


def test_agent_sessions_crud_masking_rotate_and_signature():
    client, store = make_client()
    key = _issue_key(store, ["sessions:read", "sessions:write", "tasks:read"])

    created = client.post(
        "/api/agent/sessions",
        headers=_headers(key),
        json={
            "session": "agent-demo",
            "display_name": "Agent 演示",
            "display_fields": ["event", "message"],
            "image_fields": ["screenshot"],
            "retention_days": 7,
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["ok"] is True
    session = body["session"]
    assert session["session"] == "agent-demo"
    assert session["retention_days"] == 7
    assert session["display_fields"] == ["event", "message"]
    assert session["token_mode"] == "static"
    token = body["secret"]["token"]
    assert token and token == store.titles[0]["token"]
    assert body["secret"]["receive_url"].endswith(f"/hook/agent-demo/{token}")
    assert token not in json.dumps(session)

    # 重复会话 400
    dup = client.post("/api/agent/sessions", headers=_headers(key), json={"session": "agent-demo"})
    assert dup.status_code == 400
    assert any("已存在" in e for e in dup.json()["errors"])

    # 未知字段与不可修改标识
    unknown = client.post("/api/agent/sessions", headers=_headers(key), json={"session": "x", "oops": 1})
    assert unknown.status_code == 400
    assert unknown.json()["unknown_fields"] == ["oops"]
    rename = client.patch("/api/agent/sessions/agent-demo", headers=_headers(key), json={"session": "other"})
    assert rename.status_code == 400

    # 列表 / 详情脱敏
    listed = client.get("/api/agent/sessions", headers=_headers(key)).json()
    assert listed["count"] == 1
    assert token not in json.dumps(listed)
    detail = client.get("/api/agent/sessions/agent-demo", headers=_headers(key)).json()
    assert token not in json.dumps(detail)
    assert detail["session"]["token_masked"] != token
    assert len(detail["session"]["token_masked"]) < len(token)

    # 普通修改不返回明文，也不改变 Token
    patched = client.patch(
        "/api/agent/sessions/agent-demo",
        headers=_headers(key),
        json={"display_name": "改名后的会话", "token_in_header": True},
    )
    assert patched.status_code == 200, patched.text
    pbody = patched.json()
    assert pbody["secret"] == {}
    assert pbody["session"]["display_name"] == "改名后的会话"
    assert pbody["session"]["token_in_header"] is True
    assert store.titles[0]["token"] == token

    # 开启签名并设置密钥；后续修改保留密钥且响应脱敏
    signed = client.patch(
        "/api/agent/sessions/agent-demo",
        headers=_headers(key),
        json={"signature_enabled": True, "signature_secret": "sign-secret-0123456789", "signature_window_seconds": 120},
    )
    assert signed.status_code == 200, signed.text
    assert signed.json()["session"]["signature_enabled"] is True
    assert signed.json()["session"]["signature_secret"] == "***"
    assert "sign-secret-0123456789" not in signed.text
    assert store.titles[0]["signature_secret"] == "sign-secret-0123456789"
    keep = client.patch(
        "/api/agent/sessions/agent-demo",
        headers=_headers(key),
        json={"ip_policy": "blacklist", "ip_list": ["10.0.0.1", "10.0.0.2"]},
    )
    assert keep.status_code == 200, keep.text
    assert keep.json()["session"]["ip_list"] == "10.0.0.1\n10.0.0.2"
    assert store.titles[0]["signature_secret"] == "sign-secret-0123456789"

    # 轮换接收 Token 返回新明文与 URL
    rotated = client.post(
        "/api/agent/sessions/agent-demo/rotate-token", headers=_headers(key), json={"kind": "receive"}
    )
    assert rotated.status_code == 200, rotated.text
    new_token = rotated.json()["secret"]["token"]
    assert new_token != token
    assert rotated.json()["secret"]["receive_url"].endswith(f"/hook/agent-demo/{new_token}")
    assert store.titles[0]["token"] == new_token

    # 独立查询 Token：静态模式 + 轮换
    set_read = client.patch("/api/agent/sessions/agent-demo", headers=_headers(key), json={"read_token_mode": "static"})
    assert set_read.status_code == 200, set_read.text
    read_token = set_read.json()["secret"]["read_token"]
    assert read_token and store.titles[0]["read_token"] == read_token
    rotate_read = client.post("/api/agent/sessions/agent-demo/rotate-token", headers=_headers(key), json={"kind": "read"})
    assert rotate_read.status_code == 200, rotate_read.text
    assert rotate_read.json()["secret"]["read_token"] != read_token
    invalid_kind = client.post("/api/agent/sessions/agent-demo/rotate-token", headers=_headers(key), json={"kind": "x"})
    assert invalid_kind.status_code == 400

    # 错误输入校验
    bad_ip = client.patch("/api/agent/sessions/agent-demo", headers=_headers(key), json={"ip_policy": "whitelist", "ip_list": []})
    assert bad_ip.status_code == 400
    bad_retention = client.patch("/api/agent/sessions/agent-demo", headers=_headers(key), json={"retention_mode": "custom", "retention_days": 0})
    assert bad_retention.status_code == 400

    deleted = client.delete("/api/agent/sessions/agent-demo", headers=_headers(key))
    assert deleted.status_code == 200
    assert client.get("/api/agent/sessions/agent-demo", headers=_headers(key)).status_code == 404
    assert client.delete("/api/agent/sessions/agent-demo", headers=_headers(key)).status_code == 404


def test_agent_tasks_crud_notifiers_masking_preserve_and_run(monkeypatch):
    client, store = make_client()
    admin_key = _issue_key(
        store,
        ["sessions:read", "sessions:write", "tasks:read", "tasks:write", "tasks:run", "messages:read"],
    )
    created_session = client.post("/api/agent/sessions", headers=_headers(admin_key), json={"session": "monitor"})
    assert created_session.status_code == 201

    # 创建任务：cron 多行 + 条件 + 两个通知渠道（含密钥）
    payload = {
        "session": "monitor",
        "name": "每日提醒",
        "cron": ["0 11 * * *", "30 20 * * *"],
        "enabled": True,
        "scope_type": "today",
        "day_start_hour": 4,
        "scope_hours": 24,
        "condition_logic": "all",
        "notify_when": "matched",
        "conditions": [{"type": "keyword", "value": "已领取"}],
        "notifiers": [
            {
                "type": "email",
                "config": {
                    "to": "agent@example.com",
                    "smtp_host": "smtp.example.com",
                    "smtp_port": 465,
                    "smtp_user": "bot@example.com",
                    "smtp_password": "super-secret-smtp-pass",
                    "smtp_from_name": "Bot",
                },
            },
            {"type": "pushplus", "config": {"token": "pp-secret-token", "topic": "t1", "template": "txt"}},
        ],
    }
    created = client.post("/api/agent/tasks", headers=_headers(admin_key), json=payload)
    assert created.status_code == 201, created.text
    task = created.json()["task"]
    task_id = task["id"]
    assert task["session"] == "monitor"
    assert task["cron_lines"] == ["0 11 * * *", "30 20 * * *"]
    assert len(task["schedule"]["next_runs"]) == 5
    assert task["conditions"] == [{"type": "keyword", "path": "", "value": "已领取"}]
    assert [n["type"] for n in task["notifiers"]] == ["email", "pushplus"]
    email_cfg = task["notifiers"][0]["config"]
    assert email_cfg["smtp_password"] == "***"
    assert email_cfg["smtp_host"] == "smtp.example.com"
    assert task["notifiers"][1]["config"]["token"] == "***"
    assert "super-secret-smtp-pass" not in created.text
    assert "pp-secret-token" not in created.text
    assert store.tasks[0]["notifiers"][0]["config"]["smtp_password"] == "super-secret-smtp-pass"

    # 列表与详情同样脱敏
    listed = client.get("/api/agent/tasks?session=monitor", headers=_headers(admin_key))
    assert listed.status_code == 200
    assert listed.json()["count"] == 1
    assert "super-secret-smtp-pass" not in listed.text
    detail = client.get(f"/api/agent/tasks/{task_id}", headers=_headers(admin_key))
    assert detail.status_code == 200
    assert "pp-secret-token" not in detail.text
    assert client.get(f"/api/agent/tasks/{task_id}", headers=_headers(admin_key)).json()["task"]["name"] == "每日提醒"

    # 仅改名称不触碰 notifiers，密钥保持
    renamed = client.patch(f"/api/agent/tasks/{task_id}", headers=_headers(admin_key), json={"name": "改名任务"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["task"]["name"] == "改名任务"
    assert [n["type"] for n in renamed.json()["task"]["notifiers"]] == ["email", "pushplus"]
    assert store.tasks[0]["notifiers"][0]["config"]["smtp_password"] == "super-secret-smtp-pass"

    # 传 "***" 表示沿用旧密钥，其它字段可更新；同时替换/保留渠道
    patched = client.patch(
        f"/api/agent/tasks/{task_id}",
        headers=_headers(admin_key),
        json={
            "cron": "15 9 * * *",
            "notifiers": [
                {"type": "email", "config": {"to": "new@example.com", "smtp_password": "***"}},
                {"type": "pushplus", "config": {"token": "", "topic": "t2"}},
            ],
        },
    )
    assert patched.status_code == 200, patched.text
    ptask = patched.json()["task"]
    assert ptask["cron"] == "15 9 * * *"
    assert ptask["notifiers"][0]["config"]["to"] == "new@example.com"
    assert ptask["notifiers"][0]["config"]["smtp_host"] == "smtp.example.com"
    assert ptask["notifiers"][1]["config"]["topic"] == "t2"
    assert "super-secret-smtp-pass" not in patched.text
    stored = store.tasks[0]["notifiers"]
    assert stored[0]["config"]["smtp_password"] == "super-secret-smtp-pass"
    assert stored[0]["config"]["smtp_port"] == 465
    assert stored[1]["config"]["token"] == "pp-secret-token"

    # 校验错误：无效 cron、无效会话、未知通知渠道、新建时使用 *** 占位密钥
    assert client.post("/api/agent/tasks", headers=_headers(admin_key), json={**payload, "cron": "bad cron"}).status_code == 400
    assert client.post("/api/agent/tasks", headers=_headers(admin_key), json={**payload, "session": "nope"}).status_code == 400
    bad_channel = {
        **payload,
        "name": "坏渠道",
        "notifiers": [{"type": "pager", "config": {}}],
    }
    assert client.post("/api/agent/tasks", headers=_headers(admin_key), json=bad_channel).status_code == 400
    masked_new = {
        **payload,
        "name": "占位密钥",
        "notifiers": [{"type": "email", "config": {"to": "a@example.com", "smtp_host": "smtp.example.com", "smtp_user": "u", "smtp_password": "***"}}],
    }
    resp_masked_new = client.post("/api/agent/tasks", headers=_headers(admin_key), json=masked_new)
    assert resp_masked_new.status_code == 400
    assert any("授权码" in e for e in resp_masked_new.json()["errors"])

    # 测试通知与立即运行：使用只有 tasks:run 权限的 Key
    run_key = _issue_key(store, ["tasks:read", "tasks:run", "messages:read"])
    sent_calls = []
    monkeypatch.setattr(
        "app.task_engine.send_notification",
        lambda settings, channel, notif: sent_calls.append((channel["type"], notif["subject"])) or "ok",
    )
    test_notify = client.post(f"/api/agent/tasks/{task_id}/test-notify", headers=_headers(run_key))
    assert test_notify.status_code == 200, test_notify.text
    assert test_notify.json()["sent"] == 2
    assert test_notify.json()["all_ok"] is True
    assert [c[0] for c in sent_calls] == ["email", "pushplus"]
    # tasks:write 的 Key 没有 tasks:run，应 403
    write_key = _issue_key(store, ["tasks:read", "tasks:write"])
    assert client.post(f"/api/agent/tasks/{task_id}/test-notify", headers=_headers(write_key)).status_code == 403
    assert client.post(f"/api/agent/tasks/{task_id}/run", headers=_headers(write_key)).status_code == 403

    # 立即运行：写入一条命中关键字的消息
    store.messages.append(
        {
            "id": 1,
            "source": "monitor",
            "received_at": datetime.now() - timedelta(minutes=1),
            "method": "POST",
            "content_type": "application/json",
            "remote_ip": "127.0.0.1",
            "body": '{"message":"已领取奖励"}',
            "text_content": "已领取奖励",
        }
    )
    sent_calls.clear()
    runner = _issue_key(store, ["tasks:run", "tasks:read"])
    no_write = client.patch(f"/api/agent/tasks/{task_id}", headers=_headers(runner), json={"name": "x"})
    assert no_write.status_code == 403
    run = client.post(f"/api/agent/tasks/{task_id}/run", headers=_headers(runner))
    assert run.status_code == 200, run.text
    result = run.json()["result"]
    assert result["status"] == "notified"
    assert result["notified"] == 2
    assert len(sent_calls) == 2

    # 运行日志
    logs = client.get(f"/api/agent/tasks/{task_id}/logs", headers=_headers(runner))
    assert logs.status_code == 200
    ldata = logs.json()
    assert ldata["total"] == 1
    assert ldata["logs"][0]["status"] == "notified"
    assert ldata["logs"][0]["trigger"] == "manual"
    assert ldata["logs"][0]["trigger_label"] == "手动运行"
    assert "test-notify" not in logs.text

    # 消息只读接口与权限
    assert client.get("/api/agent/messages", headers=_headers(runner)).status_code == 403
    msg_key = _issue_key(store, ["messages:read"])
    msgs = client.get("/api/agent/messages?source=monitor&keyword=已领取", headers=_headers(msg_key))
    assert msgs.status_code == 200, msgs.text
    assert msgs.json()["count"] == 1
    assert msgs.json()["messages"][0]["text_content"] == "已领取奖励"
    assert msgs.json()["messages"][0]["received_at"]
    assert client.get("/api/agent/messages?since=not-a-date", headers=_headers(msg_key)).status_code == 400
    assert client.get("/api/agent/tasks", headers=_headers(runner)).status_code == 200
    assert client.delete(f"/api/agent/tasks/{task_id}", headers=_headers(runner)).status_code == 403

    # 删除会话会级联清理任务（管理端也保持一致）
    deleted = client.delete("/api/agent/tasks/{0}".format(task_id), headers=_headers(admin_key))
    assert deleted.status_code == 200
    assert client.get(f"/api/agent/tasks/{task_id}", headers=_headers(admin_key)).status_code == 404
    assert client.delete(f"/api/agent/tasks/{task_id}", headers=_headers(admin_key)).status_code == 404
    assert client.get(f"/api/agent/tasks/{task_id}/logs", headers=_headers(admin_key)).status_code == 404


def test_agent_task_mail_gateway_notifier_masking_and_validation(monkeypatch):
    client, store = make_client()
    admin_key = _issue_key(store, ["sessions:read", "sessions:write", "tasks:read", "tasks:write", "tasks:run"])
    assert client.post("/api/agent/sessions", headers=_headers(admin_key), json={"session": "relay"}).status_code == 201

    payload = {
        "session": "relay",
        "name": "走邮件网关通知",
        "cron": "0 9 * * *",
        "conditions": [{"type": "keyword", "value": "已领取"}],
        "notifiers": [
            {
                "type": "mail_gateway",
                "config": {
                    "api_base": "http://host.docker.internal:18765",
                    "api_key": "mgw_secret_agent_key",
                    "to": "owner@qq.com",
                    "subject_prefix": "[提醒] ",
                    "from": "notice@163.com",
                },
            }
        ],
    }
    created = client.post("/api/agent/tasks", headers=_headers(admin_key), json=payload)
    assert created.status_code == 201, created.text
    task = created.json()["task"]
    task_id = task["id"]
    notifier = task["notifiers"][0]
    assert notifier["type"] == "mail_gateway"
    assert notifier["name"] == "邮件网关"
    assert notifier["config"]["api_key"] == "***"
    assert notifier["config"]["to"] == "owner@qq.com"
    assert "mgw_secret_agent_key" not in created.text
    assert "邮件网关" in task["notifier_summary"]
    assert "mgw_secret_agent_key" not in task["notifier_summary"]
    stored = store.tasks[0]["notifiers"][0]["config"]
    assert stored["api_key"] == "mgw_secret_agent_key"
    assert stored["api_base"] == "http://host.docker.internal:18765"
    assert stored["from"] == "notice@163.com"

    # 只改收件人 + 传 "***" 沿用旧密钥；未传 api_base 时保持原值
    patched = client.patch(
        f"/api/agent/tasks/{task_id}",
        headers=_headers(admin_key),
        json={"notifiers": [{"type": "mail_gateway", "config": {"to": "a@qq.com, b@qq.com", "api_key": "***"}}]},
    )
    assert patched.status_code == 200, patched.text
    cfg = patched.json()["task"]["notifiers"][0]["config"]
    assert cfg["to"] == "a@qq.com, b@qq.com"
    assert cfg["api_key"] == "***"
    assert cfg["api_base"] == "http://host.docker.internal:18765"
    assert store.tasks[0]["notifiers"][0]["config"]["api_key"] == "mgw_secret_agent_key"

    # 新建渠道缺少 api_key 或地址非法时 400
    missing_key = {
        **payload,
        "name": "缺密钥",
        "notifiers": [{"type": "mail_gateway", "config": {"to": "a@qq.com"}}],
    }
    resp_missing = client.post("/api/agent/tasks", headers=_headers(admin_key), json=missing_key)
    assert resp_missing.status_code == 400
    assert any("调用密钥" in e for e in resp_missing.json()["errors"])
    bad_base = {
        **payload,
        "name": "地址非法",
        "notifiers": [{"type": "mail_gateway", "config": {"api_base": "ftp://relay", "api_key": "mgw_x", "to": "a@qq.com"}}],
    }
    resp_base = client.post("/api/agent/tasks", headers=_headers(admin_key), json=bad_base)
    assert resp_base.status_code == 400
    assert any("邮件网关地址" in e for e in resp_base.json()["errors"])

    # 测试通知会真实走 mail_gateway 渠道（打桩 send_notification）
    sent_calls = []
    monkeypatch.setattr(
        "app.task_engine.send_notification",
        lambda settings, channel, notif: sent_calls.append(channel["type"]) or "ok",
    )
    resp = client.post(f"/api/agent/tasks/{task_id}/test-notify", headers=_headers(admin_key))
    assert resp.status_code == 200, resp.text
    assert resp.json()["sent"] == 1
    assert sent_calls == ["mail_gateway"]

    # meta 里也能看到新渠道与密钥字段
    meta = client.get("/api/agent/meta", headers=_headers(admin_key))
    assert meta.status_code == 200
    channels = meta.json()["channels"]
    assert channels["mail_gateway"]["name"] == "邮件网关"
    assert channels["mail_gateway"]["secret_fields"] == ["api_key"]