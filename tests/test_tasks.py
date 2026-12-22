from __future__ import annotations

import json
import re
import smtplib
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient

from app import task_engine
from app.config import Settings
from app.main import create_app
from app.task_engine import (
    build_notification,
    compute_window,
    evaluate_task,
    run_due_tasks,
    run_task,
    send_email,
    send_pushplus,
    send_webhook,
    send_xxtui,
    task_due,
    validate_cron_expr,
)

SECRET = "s" * 32
PASSWORD = "admin-pass-123"


class FakeTaskStore:
    def __init__(self, titles=None, messages=None):
        self.titles = list(titles or [{
            "id": 1,
            "title": "bettergi",
            "display_name": "BetterGI",
            "display_fields": ["event", "result"],
            "enabled": True,
        }])
        self.messages = list(messages or [])
        self.channels: list[dict] = []
        self.tasks: list[dict] = []
        self._channel_id = 1
        self._task_id = 1

    def ensure_schema(self):
        pass

    def close(self):
        pass

    def ping(self):
        return True

    def list_titles(self):
        return [dict(t) for t in self.titles]

    def get_title(self, title):
        for t in self.titles:
            if t.get("title") == title:
                return dict(t)
        return None

    def list_messages_full(self, *, source=None, since=None, until=None, limit=1000):
        rows = list(self.messages)
        if source:
            rows = [m for m in rows if m["source"] == source]
        if since:
            rows = [m for m in rows if m["received_at"] >= since]
        if until:
            rows = [m for m in rows if m["received_at"] <= until]
        rows.sort(key=lambda m: (m["received_at"], m["id"]), reverse=True)
        return rows[:limit]

    # channels
    def list_channels(self):
        return [dict(c) for c in self.channels]

    def get_channel(self, channel_id):
        for c in self.channels:
            if c["id"] == channel_id:
                return dict(c)
        return None

    def create_channel(self, data):
        row = dict(data)
        row["id"] = self._channel_id
        self._channel_id += 1
        self.channels.append(row)
        return row["id"]

    def update_channel(self, channel_id, data):
        for i, c in enumerate(self.channels):
            if c["id"] == channel_id:
                new = dict(data)
                new["id"] = channel_id
                self.channels[i] = new
                return

    def delete_channel(self, channel_id):
        self.channels = [c for c in self.channels if c["id"] != channel_id]

    # tasks
    def list_tasks(self, title=None, enabled_only=False):
        rows = [dict(t) for t in self.tasks]
        if title:
            rows = [t for t in rows if t.get("title") == title]
        if enabled_only:
            rows = [t for t in rows if t.get("enabled", True)]
        return rows

    def get_task(self, task_id):
        for t in self.tasks:
            if t["id"] == task_id:
                return dict(t)
        return None

    def create_task(self, data):
        row = dict(data)
        row.update({
            "id": self._task_id,
            "last_run_at": None,
            "last_status": None,
            "last_message": None,
            "condition_logic": data.get("condition_logic", "all"),
            "notify_when": data.get("notify_when", "matched"),
            "scope_type": data.get("scope_type", "today"),
            "day_start_hour": data.get("day_start_hour", 4),
            "scope_hours": data.get("scope_hours", 24),
            "conditions": list(data.get("conditions") or []),
            "channel_ids": list(data.get("channel_ids") or []),
        })
        self._task_id += 1
        self.tasks.append(row)
        return row["id"]

    def update_task(self, task_id, data):
        for i, t in enumerate(self.tasks):
            if t["id"] == task_id:
                merged = dict(t)
                merged.update(data)
                self.tasks[i] = merged
                return

    def delete_task(self, task_id):
        self.tasks = [t for t in self.tasks if t["id"] != task_id]

    def record_task_run(self, task_id, *, ran_at, status, message):
        for i, t in enumerate(self.tasks):
            if t["id"] == task_id:
                updated = dict(t)
                updated.update(last_run_at=ran_at, last_status=status, last_message=message)
                self.tasks[i] = updated
                return


def make_client(store=None):
    settings = Settings(
        admin_password=PASSWORD,
        admin_username="admin",
        session_secret=SECRET,
        smtp_host="smtp.example.com",
        smtp_port=465,
        smtp_user="from@example.com",
        smtp_password="pass",
        smtp_from_name="Hub",
    )
    store = store or FakeTaskStore()
    app = create_app(settings, store)
    return TestClient(app), store, settings


def login(client):
    resp = client.post("/admin/login", data={"username": "admin", "password": PASSWORD}, follow_redirects=False)
    assert resp.status_code == 303


def csrf_from(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


# ---------- 引擎单测 ----------
def test_validate_multiple_cron_lines_and_due_dedup():
    ok, errors = validate_cron_expr("0 11 * * *\n0 21 * * *")
    assert ok and errors == []
    bad_ok, bad_errors = validate_cron_expr("0 11 * * *\nnot a cron")
    assert not bad_ok and "第 2 条" in bad_errors[0]

    now = datetime(2026, 12, 22, 11, 0, 20)
    task = {"cron_expr": "0 11 * * *\n0 21 * * *", "enabled": True, "last_run_at": None}
    assert task_due(task, now) is True
    assert task_due(task, now.replace(hour=12)) is False
    assert task_due({**task, "last_run_at": datetime(2026, 12, 22, 11, 0, 1)}, now) is False
    assert task_due({**task, "enabled": False}, now) is False


def test_evaluate_conditions_unicode_and_json_fields():
    rows = [
        {
            "id": 1,
            "body": r'{"event":"daily.reward","result":2,"message":"\u6bcf\u65e5\u59d4\u6258\u5956\u52b1\uff1a\u5df2\u9886\u53d6"}',
            "text_content": "",
            "received_at": datetime(2026, 12, 22, 10, 48),
        },
        {
            "id": 2,
            "body": '{"event":"group.start","result":0,"message":"每日委托奖励：未领取"}',
            "text_content": "",
            "received_at": datetime(2026, 12, 22, 10, 50),
        },
    ]
    task = {
        "condition_logic": "all",
        "conditions": [
            {"type": "keyword", "value": "每日委托奖励"},
            {"type": "keyword", "value": "已领取"},
            {"type": "field_equals", "path": "event", "value": "daily.reward"},
        ],
        "notify_when": "unmatched",
    }
    result = evaluate_task(task, rows)
    assert result["matched"] is True
    assert [r["id"] for r in result["matched_rows"]] == [1]
    assert result["should_notify"] is False

    task_any = {
        "condition_logic": "any",
        "conditions": [
            {"type": "field_equals", "path": "event", "value": "group.start"},
            {"type": "field_contains", "path": "message", "value": "未领取"},
        ],
        "notify_when": "matched",
    }
    result2 = evaluate_task(task_any, rows)
    assert [r["id"] for r in result2["matched_rows"]] == [2]
    assert result2["should_notify"] is True


def test_compute_window_today_recent_all():
    now = datetime(2026, 12, 22, 11, 0)
    start, _ = compute_window({"scope_type": "today", "day_start_hour": 4}, now)
    assert start == datetime(2026, 12, 22, 4, 0)
    early = datetime(2026, 12, 22, 2, 0)
    start2, _ = compute_window({"scope_type": "today", "day_start_hour": 4}, early)
    assert start2 == datetime(2026, 12, 21, 4, 0)
    recent, _ = compute_window({"scope_type": "recent", "scope_hours": 6}, now)
    assert recent == now - timedelta(hours=6)
    all_start, _ = compute_window({"scope_type": "all"}, now)
    assert all_start is None


def test_build_notification_includes_key_fields():
    task = {
        "id": 3,
        "title": "bettergi",
        "name": "每日委托奖励检查",
        "conditions": [{"type": "keyword", "value": "每日委托奖励"}],
        "condition_logic": "all",
        "notify_when": "matched",
    }
    evaluation = {
        "matched": True,
        "matched_rows": [{
            "id": 296,
            "received_at": datetime(2026, 12, 22, 10, 48, 28),
            "body": '{"event":"daily.reward","result":2,"message":"每日委托奖励：已领取"}',
            "text_content": "",
        }],
    }
    notif = build_notification(task, "BetterGI", datetime(2026, 12, 22, 4, 0), datetime(2026, 12, 22, 11, 0), evaluation, ["event", "result"])
    assert notif["subject"] == "[BetterGI] 每日委托奖励检查"
    assert "event=daily.reward" in notif["body"]
    assert notif["payload"]["result"]["match_count"] == 1
    assert notif["payload"]["matches"][0]["id"] == 296


def test_run_task_notify_when_unmatched_and_skipped(monkeypatch):
    store = FakeTaskStore()
    channel_id = store.create_channel({"name": "测试渠道", "type": "webhook", "enabled": True, "config": {"url": "http://x"}})
    store.messages = [{
        "id": 1,
        "source": "bettergi",
        "received_at": datetime(2026, 12, 22, 10, 0),
        "body": '{"event":"daily.reward","message":"每日委托奖励：已领取"}',
        "text_content": "",
    }]
    task_id = store.create_task({
        "title": "bettergi",
        "name": "每日未领检查",
        "enabled": True,
        "cron_expr": "0 11 * * *",
        "scope_type": "today",
        "day_start_hour": 4,
        "scope_hours": 24,
        "condition_logic": "all",
        "conditions": [{"type": "keyword", "value": "每日委托奖励"}, {"type": "keyword", "value": "已领取"}],
        "notify_when": "unmatched",
        "channel_ids": [channel_id],
    })
    settings = Settings(admin_password=PASSWORD, admin_username="admin", session_secret=SECRET)
    sent = []
    monkeypatch.setattr(task_engine, "send_notification", lambda s, c, n: sent.append((c["name"], n["subject"])))

    now = datetime(2026, 12, 22, 11, 0)
    res = run_task(store, settings, store.get_task(task_id), now=now)
    assert res["status"] == "skipped"
    assert sent == []
    assert store.get_task(task_id)["last_status"] == "skipped"

    # 删除已领取消息后，未匹配 -> 应该通知
    store.messages = []
    res2 = run_task(store, settings, store.get_task(task_id), now=now)
    assert res2["status"] == "notified"
    assert sent == [("测试渠道", "[BetterGI] 每日未领检查")]
    assert store.get_task(task_id)["last_status"] == "notified"


def test_run_due_tasks_runs_only_due_enabled(monkeypatch):
    store = FakeTaskStore()
    channel_id = store.create_channel({"name": "c", "type": "webhook", "enabled": True, "config": {"url": "http://x"}})
    store.create_task({
        "title": "bettergi", "name": "到点任务", "enabled": True,
        "cron_expr": "0 11 * * *", "scope_type": "all", "condition_logic": "all",
        "conditions": [], "notify_when": "unmatched", "channel_ids": [channel_id],
    })
    store.create_task({
        "title": "bettergi", "name": "停用任务", "enabled": False,
        "cron_expr": "0 11 * * *", "scope_type": "all", "condition_logic": "all",
        "conditions": [], "notify_when": "unmatched", "channel_ids": [channel_id],
    })
    sent = []
    monkeypatch.setattr(task_engine, "send_notification", lambda s, c, n: sent.append(n["subject"]))
    settings = Settings(admin_password=PASSWORD, admin_username="admin", session_secret=SECRET)
    results = run_due_tasks(store, settings, now=datetime(2026, 12, 22, 11, 0, 5))
    assert len(results) == 1
    assert results[0]["name"] == "到点任务"
    assert results[0]["status"] == "notified"


# ---------- 渠道发送单测 ----------
class _CaptureServer:
    def __init__(self):
        self.requests: list[tuple[str, str, dict, bytes]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append((self.command, self.path, dict(self.headers), body))
                if self.path.startswith("/pushplus"):
                    payload = json.dumps({"code": 200, "msg": "ok"}).encode()
                else:
                    payload = b"ok"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _handle
            do_POST = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()


def test_webhook_pushplus_xxtui_senders():
    srv = _CaptureServer()
    try:
        payload = {"event": "webhook_hub.test", "title": "T", "message": "M"}
        send_webhook({"url": f"{srv.base}/hook", "method": "POST", "headers": "X-Token: abc"}, "标题", "正文", payload)
        method, path, headers, body = srv.requests[-1]
        assert method == "POST" and path == "/hook"
        assert headers.get("X-Token") == "abc"
        assert json.loads(body.decode())["event"] == "webhook_hub.test"

        send_webhook({"url": f"{srv.base}/hook", "method": "GET"}, "标题", "正文", payload)
        method, path, _headers, _body = srv.requests[-1]
        assert method == "GET" and "title=" in path and path.startswith("/hook?")

        send_pushplus({"token": "tok", "api_base": f"{srv.base}/pushplus", "topic": "g1"}, "标题", "正文")
        method, path, _headers, body = srv.requests[-1]
        assert method == "POST" and path == "/pushplus"
        assert json.loads(body.decode()) == {"token": "tok", "title": "标题", "content": "正文", "template": "txt", "topic": "g1"}

        send_xxtui({"token": "xt1", "api_base": srv.base, "channel": "wx"}, "标题", "正文")
        method, path, _headers, _body = srv.requests[-1]
        assert method == "GET" and path.startswith("/xt1.send?") and "channel=wx" in path
    finally:
        srv.close()


def test_send_websocket_sends_json_payload():
    from websockets.sync.server import serve

    from app.task_engine import send_websocket

    received = []
    ready = threading.Event()

    def handler(ws):
        received.append(json.loads(ws.recv()))
        ws.send("ack")

    server = serve(handler, "127.0.0.1", 0)
    port = server.socket.getsockname()[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    ready.wait(0.05)
    try:
        payload = {"event": "webhook_hub.test", "title": "T", "message": "M"}
        assert send_websocket({"url": f"ws://127.0.0.1:{port}", "headers": "X-Token: ws1"}, "标题", "正文", payload) == "ok"
        for _ in range(50):
            if received:
                break
            threading.Event().wait(0.05)
        assert received and received[0]["event"] == "webhook_hub.test"
    finally:
        server.shutdown()


def test_send_email_uses_smtp_settings(monkeypatch):
    calls = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None, context=None):
            calls["host"] = host
            calls["port"] = port

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def login(self, user, password):
            calls["login"] = (user, password)

        def sendmail(self, sender, recipients, msg):
            calls["send"] = (sender, recipients, msg)

    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    settings = Settings(
        admin_password=PASSWORD, admin_username="admin", session_secret=SECRET,
        smtp_host="smtp.example.com", smtp_port=465, smtp_user="from@example.com",
        smtp_password="secret", smtp_from="", smtp_from_name="Hub",
    )
    assert send_email(settings, {"to": "a@example.com,b@example.com", "subject_prefix": "[提醒] "}, "标题", "正文") == "ok"
    assert calls["host"] == "smtp.example.com" and calls["port"] == 465
    assert calls["login"] == ("from@example.com", "secret")
    sender, recipients, msg = calls["send"]
    assert sender == "from@example.com"
    assert recipients == ["a@example.com", "b@example.com"]
    from email import message_from_string
    from email.header import decode_header

    parsed = message_from_string(msg)
    subject = "".join(
        part.decode(charset or "utf-8") if isinstance(part, bytes) else part
        for part, charset in decode_header(parsed["Subject"])
    )
    assert subject == "[提醒]标题"
    assert parsed["From"] == "Hub <from@example.com>"


# ---------- 后台路由 ----------
def test_tasks_and_channels_require_login():
    client, _store, _settings = make_client()
    for path in ("/admin/tasks", "/admin/channels", "/admin/tasks/new", "/admin/channels/new"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/admin/login")


def test_channel_crud_and_secret_preserved():
    client, store, _settings = make_client()
    login(client)
    page = client.get("/admin/channels/new")
    token = csrf_from(page.text)
    resp = client.post(
        "/admin/channels/new",
        data={
            "csrf_token": token, "name": "微信推送", "type": "pushplus", "enabled": "1",
            "pp_token": "ptoken-123456", "pp_topic": "group1", "pp_template": "txt",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert store.channels[0]["type"] == "pushplus"
    assert store.channels[0]["config"]["token"] == "ptoken-123456"

    page = client.get("/admin/channels")
    assert "微信推送" in page.text
    assert "ptoken-123456" not in page.text

    # 重名拒绝
    bad = client.post(
        "/admin/channels/new",
        data={"csrf_token": token, "name": "微信推送", "type": "email", "enabled": "1", "email_to": "a@b.com"},
        follow_redirects=False,
    )
    assert bad.status_code == 400 and "已存在" in bad.text

    # 编辑时留空 token 保留原值
    edit_page = client.get("/admin/channels/1/edit")
    assert "ptoken-123456" not in edit_page.text
    resp = client.post(
        "/admin/channels/1/edit",
        data={
            "csrf_token": csrf_from(edit_page.text), "name": "微信推送2", "type": "pushplus", "enabled": "1",
            "pp_token": "", "pp_topic": "group2", "pp_template": "markdown",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    row = store.get_channel(1)
    assert row["name"] == "微信推送2"
    assert row["config"]["token"] == "ptoken-123456"
    assert row["config"]["template"] == "markdown"

    # 测试通知
    tested = []
    import app.routes.automation as automation_module

    original = automation_module.send_test_notification
    automation_module.send_test_notification = lambda s, c: tested.append(c["name"]) or "ok"
    try:
        resp = client.post("/admin/channels/1/test", data={"csrf_token": token}, follow_redirects=False)
        assert resp.status_code == 303 and "ok=1" in resp.headers["location"]
    finally:
        automation_module.send_test_notification = original
    assert tested == ["微信推送2"]

    # 停用 + 删除
    client.post("/admin/channels/1/toggle", data={"csrf_token": token}, follow_redirects=False)
    assert store.get_channel(1)["enabled"] is False
    client.post("/admin/channels/1/delete", data={"csrf_token": token}, follow_redirects=False)
    assert store.channels == []


def test_task_crud_multiple_cron_and_run_now(monkeypatch):
    client, store, _settings = make_client()
    login(client)
    channel_id = store.create_channel({"name": "邮箱提醒", "type": "email", "enabled": True, "config": {"to": "a@b.com"}})

    page = client.get("/admin/tasks/new?title=bettergi")
    assert "bettergi" in page.text
    token = csrf_from(page.text)
    data = {
        "csrf_token": token, "title": "bettergi", "name": "每日委托奖励检查", "enabled": "1",
        "cron_expr": "0 11 * * *\n0 21 * * *", "scope_type": "today", "day_start_hour": "4", "scope_hours": "24",
        "condition_logic": "all",
        "cond_type": ["keyword", "keyword"], "cond_path": ["", ""], "cond_value": ["每日委托奖励", "已领取"],
        "notify_when": "unmatched", "channel_ids": [str(channel_id)],
    }
    resp = client.post("/admin/tasks/new", data=data, follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/admin/tasks?notice=task_created"
    task = store.tasks[0]
    assert task["cron_expr"] == "0 11 * * *\n0 21 * * *"
    assert len(task["conditions"]) == 2
    assert task["notify_when"] == "unmatched"
    assert task["channel_ids"] == [channel_id]

    page = client.get("/admin/tasks")
    assert "每日委托奖励检查" in page.text
    assert "0 11 * * *" in page.text and "0 21 * * *" in page.text
    assert "不符合条件时通知" in page.text
    assert "邮箱提醒" in page.text

    # 非法 cron 拒绝
    bad = client.post("/admin/tasks/new", data={
        "csrf_token": token, "title": "bettergi", "name": "坏任务",
        "cron_expr": "bad cron", "scope_type": "today", "day_start_hour": "4", "scope_hours": "24",
        "condition_logic": "all", "notify_when": "matched", "channel_ids": [str(channel_id)],
    }, follow_redirects=False)
    assert bad.status_code == 400 and "cron 表达式无效" in bad.text

    # 未选渠道拒绝
    bad2 = client.post("/admin/tasks/new", data={
        "csrf_token": token, "title": "bettergi", "name": "无渠道",
        "cron_expr": "0 11 * * *", "scope_type": "today", "day_start_hour": "4", "scope_hours": "24",
        "condition_logic": "all", "notify_when": "matched",
    }, follow_redirects=False)
    assert bad2.status_code == 400 and "至少选择一个" in bad2.text

    # 编辑
    edit = client.get("/admin/tasks/1/edit")
    assert "0 21 * * *" in edit.text
    resp = client.post("/admin/tasks/1/edit", data={
        "csrf_token": csrf_from(edit.text), "title": "bettergi", "name": "改名任务", "enabled": "1",
        "cron_expr": "0 11 * * *", "scope_type": "recent", "day_start_hour": "4", "scope_hours": "12",
        "condition_logic": "any",
        "cond_type": ["field_equals"], "cond_path": ["event"], "cond_value": ["daily.reward"],
        "notify_when": "matched", "channel_ids": [str(channel_id)],
    }, follow_redirects=False)
    assert resp.status_code == 303
    task = store.get_task(1)
    assert task["name"] == "改名任务" and task["scope_type"] == "recent" and task["scope_hours"] == 12
    assert task["conditions"] == [{"type": "field_equals", "path": "event", "value": "daily.reward"}]

    # 立即运行（打桩 run_task）
    import app.routes.automation as automation_module

    original = automation_module.run_task
    automation_module.run_task = lambda s, st, t: {"status": "notified", "message": "已通知 1 个渠道", "matched": True, "notified": 1}
    try:
        resp = client.post("/admin/tasks/1/run", data={"csrf_token": token}, follow_redirects=False)
        assert resp.status_code == 303
        assert "notice=ran" in resp.headers["location"] and "result=notified" in resp.headers["location"]
    finally:
        automation_module.run_task = original

    # 停用 / 删除
    client.post("/admin/tasks/1/toggle", data={"csrf_token": token}, follow_redirects=False)
    assert store.get_task(1)["enabled"] is False
    client.post("/admin/tasks/1/delete", data={"csrf_token": token}, follow_redirects=False)
    assert store.tasks == []


def test_channel_validation_all_types():
    client, store, _settings = make_client()
    login(client)
    page = client.get("/admin/channels/new")
    token = csrf_from(page.text)

    # webhook 校验
    bad = client.post("/admin/channels/new", data={"csrf_token": token, "name": "w", "type": "webhook", "enabled": "1", "wh_url": "ftp://x"}, follow_redirects=False)
    assert bad.status_code == 400 and "http://" in bad.text
    ok = client.post("/admin/channels/new", data={"csrf_token": token, "name": "w", "type": "webhook", "enabled": "1", "wh_url": "http://192.168.10.77:9000/hook", "wh_method": "POST"}, follow_redirects=False)
    assert ok.status_code == 303

    # websocket
    ok = client.post("/admin/channels/new", data={"csrf_token": token, "name": "ws", "type": "websocket", "enabled": "1", "ws_url": "ws://192.168.10.77:9001/ws"}, follow_redirects=False)
    assert ok.status_code == 303

    # email 缺少收件人
    bad = client.post("/admin/channels/new", data={"csrf_token": token, "name": "mail", "type": "email", "enabled": "1", "email_to": ""}, follow_redirects=False)
    assert bad.status_code == 400 and "收件人" in bad.text
    ok = client.post("/admin/channels/new", data={"csrf_token": token, "name": "mail", "type": "email", "enabled": "1", "email_to": "a@b.com"}, follow_redirects=False)
    assert ok.status_code == 303

    # pushplus 缺 token
    bad = client.post("/admin/channels/new", data={"csrf_token": token, "name": "pp", "type": "pushplus", "enabled": "1", "pp_token": ""}, follow_redirects=False)
    assert bad.status_code == 400 and "token" in bad.text
    ok = client.post("/admin/channels/new", data={"csrf_token": token, "name": "pp", "type": "pushplus", "enabled": "1", "pp_token": "t1"}, follow_redirects=False)
    assert ok.status_code == 303

    # xxtui 缺 token
    bad = client.post("/admin/channels/new", data={"csrf_token": token, "name": "xx", "type": "xxtui", "enabled": "1", "xt_token": ""}, follow_redirects=False)
    assert bad.status_code == 400 and "token" in bad.text
    ok = client.post("/admin/channels/new", data={"csrf_token": token, "name": "xx", "type": "xxtui", "enabled": "1", "xt_token": "xt1", "xt_api_base": "https://wx.xtuis.cn"}, follow_redirects=False)
    assert ok.status_code == 303
    assert len(store.channels) == 5