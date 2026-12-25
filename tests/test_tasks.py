from __future__ import annotations

import json
import re
import smtplib
import threading
import urllib.parse
from datetime import datetime, timedelta
from email import message_from_string
from email.header import decode_header
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient

from app import task_engine
from app.config import Settings
from app.main import create_app
from app.task_engine import (
    build_notification,
    compute_window,
    describe_cron_line,
    describe_cron_lines,
    describe_notifiers,
    describe_relative_time,
    describe_scope,
    evaluate_task,
    humanize_duration,
    next_run_times,
    run_due_tasks,
    run_task,
    send_email,
    send_bark,
    send_dingtalk,
    send_discord,
    send_feishu,
    send_gotify,
    send_mail_gateway,
    send_ntfy,
    send_onebot,
    send_pushplus,
    send_serverchan,
    send_telegram,
    send_test_task_notification,
    send_webhook,
    send_websocket,
    send_wecom,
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
        self.tasks: list[dict] = []
        self.run_logs: list[dict] = []
        self._task_id = 1
        self._log_id = 1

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
            "scope_minutes": data.get("scope_minutes"),
            "conditions": list(data.get("conditions") or []),
            "notifiers": list(data.get("notifiers") or []),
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
        self.run_logs = [l for l in self.run_logs if l["task_id"] != task_id]

    def record_task_run(self, task_id, *, ran_at, status, message, title="", task_name="", trigger="schedule"):
        for i, t in enumerate(self.tasks):
            if t["id"] == task_id:
                updated = dict(t)
                updated.update(last_run_at=ran_at, last_status=status, last_message=message)
                self.tasks[i] = updated
                break
        self.run_logs.append({
            "id": self._log_id,
            "task_id": task_id,
            "title": title,
            "task_name": task_name,
            "ran_at": ran_at,
            "trigger_type": "manual" if trigger == "manual" else "schedule",
            "status": status,
            "message": message,
        })
        self._log_id += 1

    def list_task_run_logs(self, task_id, *, status=None, page=1, per_page=20):
        rows = [dict(l) for l in self.run_logs if l["task_id"] == task_id]
        if status:
            rows = [l for l in rows if l["status"] == status]
        rows.sort(key=lambda l: (l["ran_at"], l["id"]), reverse=True)
        total = len(rows)
        start = (page - 1) * per_page
        return rows[start : start + per_page], total


def make_client(store=None):
    settings = Settings(
        admin_password=PASSWORD,
        admin_username="admin",
        session_secret=SECRET,
    )
    store = store or FakeTaskStore()
    app = create_app(settings, store)
    return TestClient(app), store, settings


def login(client):
    resp = client.post("/admin/login", data={"username": "admin", "password": PASSWORD}, follow_redirects=False)
    assert resp.status_code == 303


def csrf_from(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def test_describe_cron_and_next_run_times():
    assert describe_cron_line("0 11 * * *") == "每天 11:00 运行"
    assert describe_cron_line("0 21 * * *") == "每天 21:00 运行"
    assert describe_cron_line("*/5 * * * *") == "每 5 分钟运行一次"
    assert describe_cron_line("0 */2 * * *") == "每 2 小时的第 0 分钟运行（从 0 点起）"
    assert describe_cron_line("30 9 * * 1-5") == "工作日 09:30 运行"
    assert describe_cron_line("0 8 * * 1,3,5") == "每周一、三、五 08:00 运行"
    assert describe_cron_line("0 11,21 * * *") == "每天 11:00、21:00 运行"

    now = datetime(2026, 12, 24, 10, 0, 0)
    single = next_run_times("0 11 * * *", count=5, now=now)
    assert [dt.strftime("%m-%d %H:%M") for dt in single] == [
        "12-24 11:00", "12-25 11:00", "12-26 11:00", "12-27 11:00", "12-28 11:00",
    ]
    multi = next_run_times("0 11 * * *\n0 21 * * *", count=5, now=now)
    assert [dt.strftime("%m-%d %H:%M") for dt in multi] == [
        "12-24 11:00", "12-24 21:00", "12-25 11:00", "12-25 21:00", "12-26 11:00",
    ]
    details = describe_cron_lines("0 11 * * *\n0 21 * * *")
    assert [d["text"] for d in details] == ["每天 11:00 运行", "每天 21:00 运行"]
    assert describe_relative_time(datetime(2026, 12, 24, 11, 0, 0), now) == "约 1 小时后"
    assert humanize_duration(timedelta(hours=10)) == "10 小时"


def test_tasks_page_shows_schedule_explanation_and_next_runs():
    store = FakeTaskStore()
    client, store, _settings = make_client(store)
    login(client)
    store.create_task({
        "title": "bettergi",
        "name": "每日检查",
        "enabled": True,
        "cron_expr": "0 11 * * *\n0 21 * * *",
        "scope_type": "today",
        "day_start_hour": 4,
        "scope_hours": 24,
        "condition_logic": "all",
        "conditions": [],
        "notify_when": "matched",
        "notifiers": [],
    })
    page = client.get("/admin/tasks")
    assert "运行计划（2 条 cron，北京时间）" in page.text
    assert "Cron（2 条，北京时间）" not in page.text
    assert "每天 11:00 运行" in page.text and "每天 21:00 运行" in page.text
    # 每条 cron 一行，行内带下次运行时间
    assert page.text.count('class="cron-chip mono"') == 2
    assert page.text.count('class="cron-next"') == 2
    assert "下次运行：" in page.text
    # 后续 5 次运行时间折叠在整条任务的一个 details 中
    assert '<details class="schedule-more">' in page.text
    assert "后续 5 次运行时间" in page.text
    section = page.text.split("后续 5 次运行时间", 1)[1].split("</ol>", 1)[0]
    assert section.count("<li>") == 5

    # 新建任务表单包含计划解读预览（同样是行内下次运行 + 折叠）
    form = client.get("/admin/tasks/new")
    assert "计划解读" in form.text
    assert "每天 11:00 运行" in form.text
    assert '<details class="schedule-more">' in form.text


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
    recent_min, _ = compute_window({"scope_type": "recent_min", "scope_minutes": 10}, now)
    assert recent_min == now - timedelta(minutes=10)
    assert describe_scope({"scope_type": "recent_min", "scope_minutes": 10}) == "最近 10 分钟"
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


def test_describe_notifiers_masks_tokens():
    text = describe_notifiers([
        {"type": "email", "config": {"to": "a@b.com"}},
        {"type": "pushplus", "config": {"token": "ptoken-123456", "topic": "g1"}},
        {"type": "xxtui", "config": {"token": "xtoken-123456", "channel": "wx"}},
        {"type": "webhook", "config": {"url": "http://x"}},
        {"type": "feishu", "config": {"webhook_url": "https://open.feishu.cn/hook/secret-token-123"}},
        {"type": "ntfy", "config": {"server": "https://ntfy.sh", "topic": "mytopic"}},
    ])
    assert "邮箱（a@b.com）" in text
    assert "PushPlus" in text and "ptoken-123456" not in text
    assert "XXTUI" in text and "xtoken-123456" not in text and "Key" in text
    assert "Webhook（http://x）" in text
    assert "飞书机器人" in text and "secret-token-123" not in text
    assert "ntfy（https://ntfy.sh/mytopic）" in text


def test_run_task_uses_task_own_notifiers(monkeypatch):
    store = FakeTaskStore()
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
        "notifiers": [
            {"type": "email", "config": {"to": "a@b.com"}},
            {"type": "pushplus", "config": {"token": "t", "topic": ""}},
        ],
    })
    settings = Settings(admin_password=PASSWORD, admin_username="admin", session_secret=SECRET)
    sent = []
    monkeypatch.setattr(task_engine, "send_notification", lambda s, c, n: sent.append((c["type"], n["subject"])))

    now = datetime(2026, 12, 22, 11, 0)
    res = run_task(store, settings, store.get_task(task_id), now=now)
    assert res["status"] == "skipped"
    assert sent == []
    assert store.get_task(task_id)["last_status"] == "skipped"

    # 删除已领取消息后，未匹配 -> 应该通知任务自己的两个渠道
    store.messages = []
    res2 = run_task(store, settings, store.get_task(task_id), now=now)
    assert res2["status"] == "notified"
    assert sorted(sent) == sorted([("email", "[BetterGI] 每日未领检查"), ("pushplus", "[BetterGI] 每日未领检查")])
    assert store.get_task(task_id)["last_status"] == "notified"

    # 没有配置渠道 -> 失败记录
    store.tasks[0]["notifiers"] = []
    res3 = run_task(store, settings, store.get_task(task_id), now=now)
    assert res3["status"] == "failed" and "没有配置通知渠道" in res3["message"]


def test_run_task_partial_failure(monkeypatch):
    store = FakeTaskStore()
    store.messages = []
    task_id = store.create_task({
        "title": "bettergi", "name": "测试", "enabled": True, "cron_expr": "0 11 * * *",
        "scope_type": "all", "condition_logic": "all", "conditions": [],
        "notify_when": "unmatched", "notifiers": [
            {"type": "email", "config": {"to": "a@b.com"}},
            {"type": "pushplus", "config": {"token": "t"}},
        ],
    })
    settings = Settings(
        admin_password=PASSWORD,
        admin_username="admin",
        session_secret=SECRET,
        notify_retry_attempts=1,
    )

    def fake_send(settings, channel, notif):
        if channel["type"] == "pushplus":
            raise RuntimeError("boom")
        return "ok"

    monkeypatch.setattr(task_engine, "send_notification", fake_send)
    res = run_task(store, settings, store.get_task(task_id), now=datetime(2026, 12, 22, 11, 0))
    assert res["status"] == "partial"
    assert "成功 1/2" in res["message"] and "PushPlus" in res["message"]
    assert "尝试 1 次" in res["message"]


def test_notification_retry_succeeds_after_transient_failure(monkeypatch):
    store = FakeTaskStore()
    store.messages = []
    task_id = store.create_task({
        "title": "bettergi", "name": "重试测试", "enabled": True, "cron_expr": "0 11 * * *",
        "scope_type": "all", "condition_logic": "all", "conditions": [],
        "notify_when": "unmatched", "notifiers": [
            {"type": "email", "config": {"to": "a@b.com"}},
        ],
    })
    settings = Settings(
        admin_password=PASSWORD,
        admin_username="admin",
        session_secret=SECRET,
        notify_retry_attempts=3,
        notify_retry_delay_ms=10,
    )
    attempts = []
    monkeypatch.setattr(task_engine.time, "sleep", lambda s: None)

    def flaky_send(settings, channel, notif):
        attempts.append(channel["type"])
        if len(attempts) < 3:
            raise RuntimeError("temporary network error")
        return "ok"

    monkeypatch.setattr(task_engine, "send_notification", flaky_send)
    res = run_task(store, settings, store.get_task(task_id), now=datetime(2026, 12, 22, 11, 0))
    assert res["status"] == "notified"
    assert len(attempts) == 3


def test_notification_channels_sent_concurrently(monkeypatch):
    import threading

    store = FakeTaskStore()
    store.messages = []
    task_id = store.create_task({
        "title": "bettergi", "name": "并发测试", "enabled": True, "cron_expr": "0 11 * * *",
        "scope_type": "all", "condition_logic": "all", "conditions": [],
        "notify_when": "unmatched", "notifiers": [
            {"type": "email", "config": {"to": "a@b.com"}},
            {"type": "pushplus", "config": {"token": "t"}},
        ],
    })
    settings = Settings(admin_password=PASSWORD, admin_username="admin", session_secret=SECRET)
    barrier = threading.Barrier(2)

    def concurrent_send(settings, channel, notif):
        # 两个渠道必须同时到达屏障，串行发送会超时失败
        barrier.wait(timeout=2)
        return "ok"

    monkeypatch.setattr(task_engine, "send_notification", concurrent_send)
    res = run_task(store, settings, store.get_task(task_id), now=datetime(2026, 12, 22, 11, 0))
    assert res["status"] == "notified"
    assert res["notified"] == 2


def test_run_due_tasks_runs_only_due_enabled(monkeypatch):
    store = FakeTaskStore()
    notifiers = [{"type": "webhook", "config": {"url": "http://x"}}]
    store.create_task({
        "title": "bettergi", "name": "到点任务", "enabled": True,
        "cron_expr": "0 11 * * *", "scope_type": "all", "condition_logic": "all",
        "conditions": [], "notify_when": "unmatched", "notifiers": notifiers,
    })
    store.create_task({
        "title": "bettergi", "name": "停用任务", "enabled": False,
        "cron_expr": "0 11 * * *", "scope_type": "all", "condition_logic": "all",
        "conditions": [], "notify_when": "unmatched", "notifiers": notifiers,
    })
    sent = []
    monkeypatch.setattr(task_engine, "send_notification", lambda s, c, n: sent.append(n["subject"]))
    settings = Settings(admin_password=PASSWORD, admin_username="admin", session_secret=SECRET)
    results = run_due_tasks(store, settings, now=datetime(2026, 12, 22, 11, 0, 5))
    assert len(results) == 1
    assert results[0]["name"] == "到点任务"
    assert results[0]["status"] == "notified"


def test_send_test_task_notification_aggregates(monkeypatch):
    task = {
        "notifiers": [
            {"type": "email", "config": {"to": "a@b.com"}},
            {"type": "pushplus", "config": {"token": "t"}},
        ]
    }
    sent = []
    monkeypatch.setattr(task_engine, "send_notification", lambda s, c, n: sent.append((c["type"], n["subject"])))
    settings = Settings(admin_password=PASSWORD, admin_username="admin", session_secret=SECRET)
    ok_count, failures = send_test_task_notification(settings, task)
    assert ok_count == 2 and failures == []
    assert [s[0] for s in sent] == ["email", "pushplus"]
    assert sent[0][1] == "[Webhook Hub] 测试通知 - 邮箱"

    monkeypatch.setattr(task_engine, "send_notification", lambda s, c, n: (_ for _ in ()).throw(RuntimeError("bad")))
    try:
        send_test_task_notification(settings, task)
        assert False, "should raise"
    except RuntimeError as exc:
        assert "邮箱: bad" in str(exc) and "PushPlus: bad" in str(exc)


def test_task_supports_extended_notification_channels():
    client, store, _settings = make_client()
    login(client)
    page = client.get("/admin/tasks/new?title=bettergi")
    token = csrf_from(page.text)
    for label in ("飞书机器人", "企业微信机器人", "钉钉机器人", "Bark", "Server酱", "Gotify", "ntfy", "Telegram", "Discord", "OneBot"):
        assert label in page.text
    channels = ["feishu", "wecom", "dingtalk", "bark", "serverchan", "gotify", "ntfy", "telegram", "discord", "onebot"]
    data = _base_task_data(
        token,
        notify_types=channels,
        notify_feishu_url="https://open.feishu.cn/open-apis/bot/v2/hook/x",
        notify_feishu_secret="fsecret-123456",
        notify_wecom_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=w1",
        notify_dingtalk_url="https://oapi.dingtalk.com/robot/send?access_token=d1",
        notify_dingtalk_secret="dsecret-123456",
        notify_bark_server="https://api.day.app/",
        notify_bark_key="barkkey-123456",
        notify_bark_group="Webhook Hub",
        notify_sc_key="SCT123456",
        notify_sc_api_base="https://sctapi.ftqq.com",
        notify_gotify_server="https://gotify.example.com/",
        notify_gotify_token="gotify-token-1",
        notify_gotify_priority="7",
        notify_ntfy_server="https://ntfy.sh/",
        notify_ntfy_topic="webhook-hub-test",
        notify_ntfy_token="tk_123456",
        notify_ntfy_priority="4",
        notify_tg_token="123456:ABC-token",
        notify_tg_chat_id="-10012345",
        notify_tg_api_base="https://api.telegram.org/",
        notify_discord_url="https://discord.com/api/webhooks/1/x",
        notify_onebot_api_base="http://127.0.0.1:3000/",
        notify_onebot_token="onebot-secret",
        notify_onebot_group_id="123456",
        notify_onebot_user_id="654321",
    )
    resp = client.post("/admin/tasks/new", data=data, follow_redirects=False)
    assert resp.status_code == 303, resp.text
    by_type = {n["type"]: n["config"] for n in store.tasks[0]["notifiers"]}
    assert by_type["feishu"] == {
        "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/x", "secret": "fsecret-123456",
    }
    assert by_type["wecom"]["webhook_url"].endswith("key=w1")
    assert by_type["dingtalk"]["secret"] == "dsecret-123456"
    assert by_type["bark"] == {"server": "https://api.day.app", "key": "barkkey-123456", "group": "Webhook Hub"}
    assert by_type["serverchan"] == {"sendkey": "SCT123456", "api_base": "https://sctapi.ftqq.com"}
    assert by_type["gotify"] == {"server": "https://gotify.example.com", "token": "gotify-token-1", "priority": 7}
    assert by_type["ntfy"] == {
        "server": "https://ntfy.sh", "topic": "webhook-hub-test", "token": "tk_123456", "priority": 4,
    }
    assert by_type["telegram"] == {
        "bot_token": "123456:ABC-token", "chat_id": "-10012345", "api_base": "https://api.telegram.org",
    }
    assert by_type["discord"]["webhook_url"].startswith("https://discord.com/api/webhooks/")
    assert by_type["onebot"]["group_id"] == "123456" and by_type["onebot"]["token"] == "onebot-secret"

    # 编辑页不泄露任何保存的密钥，并显示脱敏占位
    edit = client.get("/admin/tasks/1/edit")
    for secret in ("fsecret-123456", "dsecret-123456", "barkkey-123456", "SCT123456",
                   "gotify-token-1", "tk_123456", "123456:ABC-token", "onebot-secret",
                   "open-apis/bot/v2/hook/x", "webhook/send?key=w1", "access_token=d1",
                   "discord.com/api/webhooks/1/x"):
        assert secret not in edit.text
    assert "当前：" in edit.text
    classes = _section_classes(edit.text)
    assert all("hidden" not in classes[c].split() for c in channels)

    # 缺少必填参数时给出明确错误
    bad_page = client.get("/admin/tasks/new?title=bettergi")
    bad_token = csrf_from(bad_page.text)
    bad = client.post("/admin/tasks/new", data=_base_task_data(
        bad_token, notify_types=["bark", "gotify", "ntfy", "telegram", "onebot"],
    ))
    assert bad.status_code == 400
    for msg in ("Bark 通知需要填写设备 Key", "Gotify 服务器地址", "ntfy 通知需要填写 Topic",
                "Telegram 通知需要填写 Bot Token", "OneBot 通知需至少填写 QQ 号或群号"):
        assert msg in bad.text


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

        send_xxtui({"token": "xt1", "api_base": srv.base, "channel": "WX_MP"}, "标题", "正文")
        method, path, headers, body = srv.requests[-1]
        assert method == "POST" and path == "/xxtui/xt1"
        assert "application/x-www-form-urlencoded" in headers.get("Content-Type", "")
        form = dict(urllib.parse.parse_qsl(body.decode()))
        assert form == {"title": "标题", "content": "正文", "from": "Webhook Hub", "channel": "WX_MP"}
    finally:
        srv.close()


def test_extended_notification_senders():
    srv = _CaptureServer()
    try:
        # 飞书：文本消息 + 加签字段
        send_feishu({"webhook_url": f"{srv.base}/feishu", "secret": "sec"}, "标题", "正文")
        method, path, _headers, body = srv.requests[-1]
        assert method == "POST" and path == "/feishu"
        payload = json.loads(body.decode())
        assert payload["msg_type"] == "text"
        assert payload["content"]["text"] == "标题\n\n正文"
        assert payload["timestamp"] and payload["sign"]

        send_wecom({"webhook_url": f"{srv.base}/wecom"}, "标题", "正文")
        _method, path, _headers, body = srv.requests[-1]
        assert path == "/wecom"
        assert json.loads(body.decode()) == {"msgtype": "text", "text": {"content": "标题\n\n正文"}}

        send_dingtalk({"webhook_url": f"{srv.base}/dingtalk", "secret": "SEC123"}, "标题", "正文")
        _method, path, _headers, body = srv.requests[-1]
        assert path.startswith("/dingtalk?") and "timestamp=" in path and "sign=" in path
        assert json.loads(body.decode())["text"]["content"] == "标题\n\n正文"

        send_bark({"server": srv.base, "key": "bark-key", "group": "组"}, "标题", "正文")
        _method, path, _headers, body = srv.requests[-1]
        assert path == "/push"
        assert json.loads(body.decode()) == {
            "device_key": "bark-key", "title": "标题", "body": "正文", "group": "组",
        }

        send_serverchan({"sendkey": "SCT1", "api_base": f"{srv.base}/sc"}, "标题", "正文")
        _method, path, headers, body = srv.requests[-1]
        assert path == "/sc/SCT1.send"
        assert "application/x-www-form-urlencoded" in headers.get("Content-Type", "")
        form = dict(urllib.parse.parse_qsl(body.decode()))
        assert form["title"] == "标题" and form["desp"] == "正文"

        send_gotify({"server": srv.base, "token": "gt1", "priority": 8}, "标题", "正文")
        _method, path, _headers, body = srv.requests[-1]
        assert path == "/message?token=gt1"
        assert json.loads(body.decode()) == {"title": "标题", "message": "正文", "priority": 8}

        send_ntfy({"server": srv.base, "topic": "topic1", "token": "tk1", "priority": 4}, "标题", "正文")
        _method, path, headers, body = srv.requests[-1]
        assert path == "/"
        assert headers.get("Authorization") == "Bearer tk1"
        assert json.loads(body.decode()) == {
            "topic": "topic1", "title": "标题", "message": "正文", "priority": 4,
        }

        send_telegram({"bot_token": "123:ABC", "chat_id": "-1001", "api_base": srv.base}, "标题", "正文")
        _method, path, _headers, body = srv.requests[-1]
        assert path == "/bot123:ABC/sendMessage"
        assert json.loads(body.decode())["chat_id"] == "-1001"
        assert json.loads(body.decode())["text"] == "标题\n\n正文"

        send_discord({"webhook_url": f"{srv.base}/discord"}, "标题", "正文")
        _method, path, _headers, body = srv.requests[-1]
        assert path == "/discord"
        assert json.loads(body.decode())["content"] == "标题\n\n正文"

        send_onebot({
            "api_base": srv.base, "token": "ob-token", "group_id": "12345", "user_id": "678",
        }, "标题", "正文")
        _method, path, headers, body = srv.requests[-1]
        assert path == "/send_group_msg"
        assert headers.get("Authorization") == "Bearer ob-token"
        assert json.loads(body.decode()) == {"group_id": 12345, "message": "标题\n\n正文"}

        send_onebot({"api_base": srv.base, "user_id": "678"}, "标题", "正文")
        _method, path, _headers, body = srv.requests[-1]
        assert path == "/send_private_msg"
        assert json.loads(body.decode()) == {"user_id": 678, "message": "标题\n\n正文"}
    finally:
        srv.close()


def test_send_mail_gateway_posts_to_relay():
    seen: list[tuple[str, str | None, dict]] = []
    outer = seen

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            outer.append((self.path, self.headers.get("X-API-Key"), body))
            if "失败" in str(body.get("subject") or ""):
                payload = json.dumps({"ok": False, "code": "send_failed", "error": "SMTP 认证失败"}).encode()
                status = 502
            else:
                payload = json.dumps({"ok": True, "id": "s_1", "mode": "auto"}).encode()
                status = 200
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        cfg = {"api_base": base, "api_key": "mgw_test_agent_key", "to": "a@qq.com, b@qq.com", "subject_prefix": "[提醒] "}
        assert send_mail_gateway(None, cfg, "任务通知", "正文") == "ok"
        path, key, body = seen[-1]
        assert path == "/api/v1/send"
        assert key == "mgw_test_agent_key"
        assert body == {"to": ["a@qq.com", "b@qq.com"], "subject": "[提醒]任务通知", "text": "正文"}

        # 指定发件邮箱时带上 from（不走自动均衡）
        send_mail_gateway(None, {**cfg, "from": "notice@163.com"}, "日报", "见正文")
        assert seen[-1][2]["from"] == "notice@163.com"
        assert seen[-1][2]["subject"] == "[提醒]日报"

        # 收件人 / 密钥 / 地址缺失时本地直接报错，不发请求
        count_before = len(seen)
        for bad_cfg, keyword in (
            ({**cfg, "to": ""}, "收件人"),
            ({**cfg, "api_key": ""}, "调用密钥"),
            ({**cfg, "api_base": "ftp://relay"}, "邮件网关地址"),
        ):
            try:
                send_mail_gateway(None, bad_cfg, "x", "y")
                raise AssertionError("should raise for " + keyword)
            except RuntimeError as exc:
                assert keyword in str(exc)
        assert len(seen) == count_before

        # 中转站返回 502 / ok=false 时抛出带错误码与原因的异常
        try:
            send_mail_gateway(None, cfg, "失败的通知", "正文")
            raise AssertionError("should raise")
        except RuntimeError as exc:
            assert "send_failed" in str(exc) and "SMTP 认证失败" in str(exc)
    finally:
        srv.shutdown()

    # 列表摘要脱敏
    summary = describe_notifiers([
        {"type": "mail_gateway", "config": {"to": "a@qq.com", "api_key": "mgw_abcdef123456"}},
    ])
    assert "邮件网关" in summary and "a@qq.com" in summary
    assert "mgw_abcdef123456" not in summary

    # send_notification 已接入该渠道（按 type 分发到 send_mail_gateway）
    called = []
    original = task_engine.send_mail_gateway
    try:
        task_engine.send_mail_gateway = lambda settings, config, subject, body: called.append((config.get("api_key"), subject, body)) or "ok"
        task_engine.send_notification(None, {"type": "mail_gateway", "config": cfg}, {"subject": "S", "body": "B", "payload": {}})
    finally:
        task_engine.send_mail_gateway = original
    assert called == [("mgw_test_agent_key", "S", "B")]


def test_send_websocket_sends_json_payload():
    from websockets.sync.server import serve

    received = []

    def handler(ws):
        received.append(json.loads(ws.recv()))
        ws.send("ack")

    server = serve(handler, "127.0.0.1", 0)
    port = server.socket.getsockname()[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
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


def test_send_email_uses_task_own_smtp_config(monkeypatch):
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
    # 不需要服务环境变量，所有 SMTP 参数都来自任务自己的配置
    settings = Settings(admin_password=PASSWORD, admin_username="admin", session_secret=SECRET)
    config = {
        "to": "a@example.com,b@example.com",
        "subject_prefix": "[提醒] ",
        "smtp_host": "smtp.163.com",
        "smtp_port": 465,
        "smtp_user": "from@163.com",
        "smtp_password": "secret",
        "smtp_from_name": "1panel-ali",
    }
    assert send_email(settings, config, "标题", "正文") == "ok"
    assert calls["host"] == "smtp.163.com" and calls["port"] == 465
    assert calls["login"] == ("from@163.com", "secret")
    sender, recipients, msg = calls["send"]
    assert sender == "from@163.com"
    assert recipients == ["a@example.com", "b@example.com"]
    parsed = message_from_string(msg)
    subject = "".join(
        part.decode(charset or "utf-8") if isinstance(part, bytes) else part
        for part, charset in decode_header(parsed["Subject"])
    )
    assert subject == "[提醒]标题"
    assert parsed["From"] == "1panel-ali <from@163.com>"

    for key, expected in (
        ("smtp_host", "SMTP 服务器未配置"),
        ("smtp_user", "SMTP 账号未配置"),
        ("smtp_password", "SMTP 授权码未配置"),
    ):
        broken = dict(config)
        broken[key] = ""
        try:
            send_email(settings, broken, "标题", "正文")
            assert False, f"should fail when {key} empty"
        except RuntimeError as exc:
            assert expected in str(exc)


# ---------- 后台路由 ----------
def test_tasks_require_login_and_channels_entry_redirects():
    client, _store, _settings = make_client()
    for path in ("/admin/tasks", "/admin/tasks/new"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/admin/login")
    resp = client.get("/admin/channels", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/admin/tasks"


def _base_task_data(token: str, **extra):
    data = {
        "csrf_token": token,
        "title": "bettergi",
        "name": "每日委托奖励检查",
        "enabled": "1",
        "cron_expr": "0 11 * * *\n0 21 * * *",
        "scope_type": "today",
        "day_start_hour": "4",
        "scope_hours": "24",
        "scope_minutes": "10",
        "condition_logic": "all",
        "cond_type": ["keyword", "keyword"],
        "cond_path": ["", ""],
        "cond_value": ["每日委托奖励", "已领取"],
        "notify_when": "unmatched",
    }
    data.update(extra)
    return data


def _email_fields(**extra):
    data = {
        "notify_email_to": "a@b.com",
        "notify_email_smtp_host": "smtp.163.com",
        "notify_email_smtp_port": "465",
        "notify_email_smtp_user": "from@163.com",
        "notify_email_smtp_pass": "email-secret-123",
        "notify_email_smtp_from_name": "1panel-ali",
    }
    data.update(extra)
    return data


def _section_classes(html: str) -> dict[str, str]:
    return {
        name: classes
        for classes, name in re.findall(r'<div class="([^"]*)" data-notifier-section="([^"]+)"', html)
    }


def test_task_crud_inline_notifiers_and_run_test(monkeypatch):
    client, store, _settings = make_client()
    login(client)
    page = client.get("/admin/tasks/new?title=bettergi")
    assert "bettergi" in page.text
    assert "通知渠道（仅当前任务生效）" in page.text
    assert "/admin/channels/new" not in page.text
    assert "/static/app.js?v=" in page.text
    # 表单提示里不再出现个人邮箱，XXTUI 指向 xxtui.com 且不叫“虾推啥”
    assert "zlzzz122@163.com" not in page.text
    assert "1554764876@qq.com" not in page.text
    assert "虾推啥" not in page.text and "xtuis.cn" not in page.text
    assert "xxtui.com" in page.text and "https://www.xxtui.com" in page.text
    assert "WX_MP" in page.text and "DING_ROBOT" in page.text
    # 默认未勾选任何渠道，各渠道配置区都不展示
    classes = _section_classes(page.text)
    assert set(classes) == {
        "webhook", "websocket", "email", "mail_gateway", "feishu", "wecom", "dingtalk", "bark",
        "serverchan", "gotify", "ntfy", "pushplus", "xxtui", "telegram", "discord", "onebot",
    }
    assert all("hidden" in cls.split() for cls in classes.values())
    token = csrf_from(page.text)

    data = _base_task_data(
        token,
        notify_types=["email", "pushplus", "webhook"],
        notify_email_subject_prefix="[提醒]",
        notify_pp_token="ptoken-123456",
        notify_pp_topic="group1",
        notify_pp_template="txt",
        notify_webhook_url="http://192.168.10.77:9000/hook",
        notify_webhook_method="POST",
        notify_webhook_headers="X-Token: abc",
        notify_webhook_content_type="application/json",
        **_email_fields(),
    )
    resp = client.post("/admin/tasks/new", data=data, follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/admin/tasks?notice=task_created"
    task = store.tasks[0]
    assert task["cron_expr"] == "0 11 * * *\n0 21 * * *"
    assert len(task["conditions"]) == 2
    assert task["notify_when"] == "unmatched"
    by_type = {n["type"]: n["config"] for n in task["notifiers"]}
    assert by_type["email"] == {
        "to": "a@b.com",
        "subject_prefix": "[提醒]",
        "smtp_host": "smtp.163.com",
        "smtp_port": 465,
        "smtp_user": "from@163.com",
        "smtp_password": "email-secret-123",
        "smtp_from_name": "1panel-ali",
    }
    assert by_type["pushplus"] == {"token": "ptoken-123456", "topic": "group1", "template": "txt"}
    assert by_type["webhook"]["url"] == "http://192.168.10.77:9000/hook"

    page = client.get("/admin/tasks")
    assert "每日委托奖励检查" in page.text
    assert "0 11 * * *" in page.text and "0 21 * * *" in page.text
    assert "不符合条件时通知" in page.text
    assert "邮箱（a@b.com）" in page.text
    assert "ptoken-123456" not in page.text
    assert "pto*******456" in page.text

    # 编辑表单不回显完整 Token / 授权码，但有脱敏提示；只展示已勾选渠道的配置区
    edit = client.get("/admin/tasks/1/edit")
    assert "0 21 * * *" in edit.text
    assert "ptoken-123456" not in edit.text
    assert "pto*******456" in edit.text
    assert "email-secret-123" not in edit.text
    assert "留空不修改" in edit.text
    assert "smtp.163.com" in edit.text and "from@163.com" in edit.text
    classes = _section_classes(edit.text)
    assert "hidden" not in classes["email"].split()
    assert "hidden" not in classes["pushplus"].split()
    assert "hidden" not in classes["webhook"].split()
    assert "hidden" in classes["websocket"].split()
    assert "hidden" in classes["xxtui"].split()

    # 编辑时留空 PushPlus token / SMTP 授权码保留原值，并改为仅邮箱渠道
    resp = client.post("/admin/tasks/1/edit", data=_base_task_data(
        csrf_from(edit.text),
        title="bettergi", name="改名任务",
        scope_type="recent", scope_hours="12", condition_logic="any",
        cond_type=["field_equals"], cond_path=["event"], cond_value=["daily.reward"],
        notify_when="matched",
        notify_types=["email"],
        **_email_fields(
            notify_email_smtp_pass="",
            notify_email_smtp_port="587",
            notify_email_smtp_host="smtp.example.com",
            notify_email_to="c@d.com",
            notify_email_smtp_from_name="提醒助手",
            notify_email_subject_prefix="[每日]",
        ),
    ), follow_redirects=False)
    assert resp.status_code == 303
    task = store.get_task(1)
    assert task["name"] == "改名任务" and task["scope_type"] == "recent" and task["scope_hours"] == 12
    assert task["conditions"] == [{"type": "field_equals", "path": "event", "value": "daily.reward"}]
    assert task["notifiers"] == [{
        "type": "email",
        "config": {
            "to": "c@d.com",
            "subject_prefix": "[每日]",
            "smtp_host": "smtp.example.com",
            "smtp_port": 587,
            "smtp_user": "from@163.com",
            "smtp_password": "email-secret-123",
            "smtp_from_name": "提醒助手",
        },
    }]

    # 立即运行
    import app.routes.automation as automation_module

    original_run = automation_module.run_task
    automation_module.run_task = lambda s, st, t, **kw: {"status": "notified", "message": "已通知 1 个渠道", "matched": True, "notified": 1}
    try:
        resp = client.post("/admin/tasks/1/run", data={"csrf_token": token}, follow_redirects=False)
        assert resp.status_code == 303
        assert "notice=ran" in resp.headers["location"] and "result=notified" in resp.headers["location"]
    finally:
        automation_module.run_task = original_run

    # 测试通知（打桩）
    tested = []
    original_test = automation_module.send_test_task_notification
    automation_module.send_test_task_notification = lambda s, t: tested.append(t["name"]) or (1, [])
    try:
        resp = client.post("/admin/tasks/1/test-notify", data={"csrf_token": token}, follow_redirects=False)
        assert resp.status_code == 303
        assert "notice=tested" in resp.headers["location"] and "ok=1" in resp.headers["location"]
    finally:
        automation_module.send_test_task_notification = original_test
    assert tested == ["改名任务"]

    # 停用 / 删除
    client.post("/admin/tasks/1/toggle", data={"csrf_token": token}, follow_redirects=False)
    assert store.get_task(1)["enabled"] is False
    client.post("/admin/tasks/1/delete", data={"csrf_token": token}, follow_redirects=False)
    assert store.tasks == []


def test_task_run_logs_recorded_and_query_page():
    store = FakeTaskStore()
    settings = Settings(admin_password=PASSWORD, admin_username="admin", session_secret=SECRET)
    login_client, store, settings = make_client(store)
    login(login_client)
    task_id = store.create_task({
        "title": "bettergi",
        "name": "每日委托奖励检查",
        "enabled": True,
        "cron_expr": "0 11 * * *",
        "scope_type": "today",
        "day_start_hour": 4,
        "scope_hours": 24,
        "condition_logic": "all",
        "conditions": [{"type": "keyword", "path": "", "value": "每日委托奖励"}],
        "notify_when": "matched",
        "notifiers": [],
    })
    task = store.get_task(task_id)

    # 手动运行记录 manual 触发；无匹配消息 -> skipped
    res = run_task(store, settings, task, now=datetime(2026, 12, 24, 11, 0, 0), manual=True)
    assert res["status"] == "skipped"
    # 模拟一次定时触发失败
    store.record_task_run(
        task_id,
        ran_at=datetime(2026, 12, 24, 12, 0, 0),
        status="failed",
        message="通知发送失败：邮箱: SMTP 授权码未配置",
        title="bettergi",
        task_name="每日委托奖励检查",
        trigger="schedule",
    )
    assert len(store.run_logs) == 2
    assert store.run_logs[0]["trigger_type"] == "manual"
    assert store.run_logs[0]["status"] == "skipped"
    assert store.run_logs[0]["task_name"] == "每日委托奖励检查"

    page = login_client.get(f"/admin/tasks/{task_id}/logs")
    assert page.status_code == 200
    assert "每日委托奖励检查" in page.text
    assert "无需通知" in page.text and "手动运行" in page.text
    assert "通知失败" in page.text and "定时触发" in page.text
    assert "SMTP 授权码未配置" in page.text
    # 运行日志入口出现在任务列表
    tasks_page = login_client.get("/admin/tasks")
    assert f"/admin/tasks/{task_id}/logs" in tasks_page.text
    assert "运行日志" in tasks_page.text

    # 按状态筛选
    failed_only = login_client.get(f"/admin/tasks/{task_id}/logs?status=failed")
    assert failed_only.status_code == 200
    assert "通知失败" in failed_only.text
    assert "未命中消息" not in failed_only.text
    assert "共 1 条日志" in failed_only.text

    # 任务不存在时回到任务列表
    missing = login_client.get("/admin/tasks/999/logs", follow_redirects=False)
    assert missing.status_code == 303 and missing.headers["location"] == "/admin/tasks"

    # 删除任务时一并清理该任务的运行日志
    login_client.post(f"/admin/tasks/{task_id}/delete", data={"csrf_token": csrf_from(login_client.get('/admin/tasks').text)}, follow_redirects=False)
    assert store.run_logs == []


def test_task_validation_cron_and_notifier_fields():
    client, store, _settings = make_client()
    login(client)
    page = client.get("/admin/tasks/new")
    token = csrf_from(page.text)

    # 未配置渠道
    bad = client.post("/admin/tasks/new", data=_base_task_data(token), follow_redirects=False)
    assert bad.status_code == 400 and "至少配置一种通知渠道" in bad.text

    # 非法 cron
    bad = client.post("/admin/tasks/new", data=_base_task_data(token, cron_expr="bad cron", notify_types=["email"], **_email_fields()), follow_redirects=False)
    assert bad.status_code == 400 and "cron 表达式无效" in bad.text

    # Webhook 地址
    bad = client.post("/admin/tasks/new", data=_base_task_data(token, notify_types=["webhook"], notify_webhook_url="ftp://x"), follow_redirects=False)
    assert bad.status_code == 400 and "http://" in bad.text

    # WebSocket 地址
    bad = client.post("/admin/tasks/new", data=_base_task_data(token, notify_types=["websocket"], notify_ws_url="http://x"), follow_redirects=False)
    assert bad.status_code == 400 and "ws://" in bad.text

    # 邮箱缺少收件人 / SMTP 服务器 / 端口 / 账号 / 授权码
    bad = client.post("/admin/tasks/new", data=_base_task_data(token, notify_types=["email"], **_email_fields(notify_email_to="")), follow_redirects=False)
    assert bad.status_code == 400 and "收件人" in bad.text
    bad = client.post("/admin/tasks/new", data=_base_task_data(token, notify_types=["email"], **_email_fields(notify_email_smtp_host="")), follow_redirects=False)
    assert bad.status_code == 400 and "SMTP 服务器" in bad.text
    bad = client.post("/admin/tasks/new", data=_base_task_data(token, notify_types=["email"], **_email_fields(notify_email_smtp_host="https://smtp.163.com")), follow_redirects=False)
    assert bad.status_code == 400 and "只需填写主机名" in bad.text
    bad = client.post("/admin/tasks/new", data=_base_task_data(token, notify_types=["email"], **_email_fields(notify_email_smtp_port="70000")), follow_redirects=False)
    assert bad.status_code == 400 and "SMTP 端口" in bad.text
    bad = client.post("/admin/tasks/new", data=_base_task_data(token, notify_types=["email"], **_email_fields(notify_email_smtp_user="")), follow_redirects=False)
    assert bad.status_code == 400 and "SMTP 账号" in bad.text
    bad = client.post("/admin/tasks/new", data=_base_task_data(token, notify_types=["email"], **_email_fields(notify_email_smtp_pass="")), follow_redirects=False)
    assert bad.status_code == 400 and "授权码" in bad.text

    # 提交出错时保留已勾选的邮箱配置区展示，未勾选渠道仍隐藏
    classes = _section_classes(bad.text)
    assert "hidden" not in classes["email"].split()
    assert "hidden" in classes["webhook"].split()

    # PushPlus / XXTUI 缺少 token
    bad = client.post("/admin/tasks/new", data=_base_task_data(token, notify_types=["pushplus"], notify_pp_token=""), follow_redirects=False)
    assert bad.status_code == 400 and "PushPlus" in bad.text
    bad = client.post("/admin/tasks/new", data=_base_task_data(token, notify_types=["xxtui"], notify_xt_token=""), follow_redirects=False)
    assert bad.status_code == 400 and "XXTUI" in bad.text
    assert store.tasks == []

    # 五种全部合法
    ok = client.post("/admin/tasks/new", data=_base_task_data(
        token,
        notify_types=["webhook", "websocket", "email", "pushplus", "xxtui"],
        notify_webhook_url="http://x/hook",
        notify_ws_url="ws://x/ws",
        notify_pp_token="pt",
        notify_xt_token="xt",
        notify_xt_api_base="https://www.xxtui.com",
        notify_xt_channel="WX_QY_ROBOT",
        **_email_fields(),
    ), follow_redirects=False)
    assert ok.status_code == 303
    assert len(store.tasks[0]["notifiers"]) == 5
    xxtui_cfg = {n["type"]: n["config"] for n in store.tasks[0]["notifiers"]}["xxtui"]
    assert xxtui_cfg == {"token": "xt", "api_base": "https://www.xxtui.com", "channel": "WX_QY_ROBOT"}

    # XXTUI 推送通道不合法
    bad = client.post("/admin/tasks/new", data=_base_task_data(
        token, notify_types=["xxtui"], notify_xt_token="xt", notify_xt_channel="wx",
    ), follow_redirects=False)
    assert bad.status_code == 400 and "推送通道无效" in bad.text

    # XXTUI 不填服务地址时默认使用 xxtui.com，通道留空
    default_ok = client.post("/admin/tasks/new", data=_base_task_data(
        token, notify_types=["xxtui"], notify_xt_token="xt-default",
    ), follow_redirects=False)
    assert default_ok.status_code == 303
    default_cfg = store.tasks[-1]["notifiers"][0]["config"]
    assert default_cfg == {"token": "xt-default", "api_base": "https://www.xxtui.com", "channel": ""}

def test_task_scope_recent_minutes_saved_and_validated():
    client, store, _settings = make_client()
    login(client)
    page = client.get("/admin/tasks/new?title=bettergi")
    assert "最近 N 分钟" in page.text and 'name="scope_minutes"' in page.text
    token = csrf_from(page.text)

    bad = client.post("/admin/tasks/new", data=_base_task_data(
        token, scope_type="recent_min", scope_minutes="0",
        notify_types=["email"], **_email_fields()), follow_redirects=False)
    assert bad.status_code == 400 and "回溯分钟数需为 1~10080 的整数" in bad.text

    ok = client.post("/admin/tasks/new", data=_base_task_data(
        token, scope_type="recent_min", scope_minutes="10",
        notify_types=["email"], **_email_fields()), follow_redirects=False)
    assert ok.status_code == 303
    task = store.tasks[0]
    assert task["scope_type"] == "recent_min" and task["scope_minutes"] == 10

    listed = client.get("/admin/tasks")
    assert "最近 10 分钟" in listed.text
