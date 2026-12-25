"""Web 管理后台：会话定时任务（每条任务单独配置通知渠道）。"""
from __future__ import annotations

import asyncio
import logging
import math
import re
from datetime import datetime
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..task_engine import (
    CHANNEL_TYPES,
    CONDITION_TYPES,
    MAIL_GATEWAY_DEFAULT_BASE,
    NOTIFY_WHEN,
    SCOPE_TYPES,
    TASK_STATUS_LABELS,
    TASK_TRIGGER_LABELS,
    XXTUI_CHANNELS,
    XXTUI_DEFAULT_BASE,
    describe_conditions,
    describe_cron_lines,
    describe_notifiers,
    describe_relative_time,
    describe_scope,
    humanize_duration,
    next_run_times,
    run_task,
    send_test_task_notification,
    split_cron_lines,
    validate_cron_expr,
)
from ..timeutil import now_naive
from ..web import templates
from ..web_auth import COOKIE_NAME, load_session, verify_csrf

log = logging.getLogger("webhook_hub.automation")

router = APIRouter()

NOTICES = {
    "task_created": "定时任务已创建。",
    "task_saved": "定时任务已保存。",
    "task_deleted": "定时任务已删除。",
}


# ---------- 通用辅助 ----------
def _session(request: Request) -> dict | None:
    settings = request.app.state.settings
    return load_session(request.cookies.get(COOKIE_NAME), settings.session_secret, settings.session_max_age)


def _login_redirect(request: Request) -> RedirectResponse:
    next_path = request.url.path or "/admin/tasks"
    return RedirectResponse(url="/admin/login?next=" + quote(next_path, safe="/"), status_code=303)


def _forbidden_page(message: str = "请求无效或已过期，请返回上一页刷新后重试。") -> HTMLResponse:
    return HTMLResponse(
        status_code=403,
        content=(
            "<!doctype html><html lang='zh-CN'><meta charset='utf-8'><title>403</title>"
            "<body style='font-family:system-ui;padding:32px'>"
            f"<h1>403</h1><p>{message}</p><p><a href='/admin'>返回管理后台</a></p></body></html>"
        ),
    )


def _mask(value: str | None) -> str:
    if not value:
        return ""
    if len(value) <= 6:
        return "*" * len(value)
    return value[:3] + "*" * (len(value) - 6) + value[-3:]


# ---------- 会话定时任务 ----------
NOTIFIER_FORM_FIELDS = (
    "notify_webhook_url", "notify_webhook_method", "notify_webhook_headers",
    "notify_webhook_body_template", "notify_webhook_content_type",
    "notify_ws_url", "notify_ws_headers",
    "notify_email_to", "notify_email_subject_prefix",
    "notify_email_smtp_host", "notify_email_smtp_port", "notify_email_smtp_user",
    "notify_email_smtp_pass", "notify_email_smtp_from_name",
    "notify_mg_api_base", "notify_mg_api_key", "notify_mg_to",
    "notify_mg_subject_prefix", "notify_mg_from",
    "notify_pp_token", "notify_pp_topic", "notify_pp_template",
    "notify_xt_token", "notify_xt_api_base", "notify_xt_channel",
    "notify_feishu_url", "notify_feishu_secret",
    "notify_wecom_url",
    "notify_dingtalk_url", "notify_dingtalk_secret",
    "notify_bark_server", "notify_bark_key", "notify_bark_group",
    "notify_sc_key", "notify_sc_api_base",
    "notify_gotify_server", "notify_gotify_token", "notify_gotify_priority",
    "notify_ntfy_server", "notify_ntfy_topic", "notify_ntfy_token", "notify_ntfy_priority",
    "notify_tg_token", "notify_tg_chat_id", "notify_tg_api_base",
    "notify_discord_url",
    "notify_onebot_api_base", "notify_onebot_token", "notify_onebot_user_id", "notify_onebot_group_id",
)


def _task_values(task: dict | None = None, submitted: dict | None = None) -> dict:
    if submitted is not None:
        return dict(submitted)
    row = task or {}
    conditions = row.get("conditions") or []
    if not conditions:
        conditions = [{"type": "keyword", "path": "", "value": ""}]
    notifiers = {n.get("type"): (n.get("config") or {}) for n in (row.get("notifiers") or []) if isinstance(n, dict)}
    wh = notifiers.get("webhook") or {}
    ws = notifiers.get("websocket") or {}
    email = notifiers.get("email") or {}
    mg = notifiers.get("mail_gateway") or {}
    pp = notifiers.get("pushplus") or {}
    xt = notifiers.get("xxtui") or {}
    feishu = notifiers.get("feishu") or {}
    wecom = notifiers.get("wecom") or {}
    dingtalk = notifiers.get("dingtalk") or {}
    bark = notifiers.get("bark") or {}
    sc = notifiers.get("serverchan") or {}
    gotify = notifiers.get("gotify") or {}
    ntfy = notifiers.get("ntfy") or {}
    tg = notifiers.get("telegram") or {}
    discord = notifiers.get("discord") or {}
    ob = notifiers.get("onebot") or {}
    return {
        "title": row.get("title") or "",
        "name": row.get("name") or "",
        "enabled": bool(row.get("enabled", True)),
        "cron_expr": row.get("cron_expr") or "0 11 * * *",
        "scope_type": row.get("scope_type") or "today",
        "day_start_hour": str(row.get("day_start_hour") if row.get("day_start_hour") is not None else 4),
        "scope_hours": str(row.get("scope_hours") or 24),
        "scope_minutes": str(row.get("scope_minutes") or 10),
        "condition_logic": row.get("condition_logic") or "all",
        "notify_when": row.get("notify_when") or "matched",
        "conditions": [
            {
                "type": c.get("type") or "keyword",
                "path": c.get("path") or "",
                "value": c.get("value") or "",
            }
            for c in conditions
        ],
        "notify_types": [t for t in CHANNEL_TYPES if t in notifiers],
        "notify_webhook_url": wh.get("url") or "",
        "notify_webhook_method": wh.get("method") or "POST",
        "notify_webhook_headers": wh.get("headers") or "",
        "notify_webhook_body_template": wh.get("body_template") or "",
        "notify_webhook_content_type": wh.get("content_type") or "application/json",
        "notify_ws_url": ws.get("url") or "",
        "notify_ws_headers": ws.get("headers") or "",
        "notify_email_to": email.get("to") or "",
        "notify_email_subject_prefix": email.get("subject_prefix") or "",
        "notify_email_smtp_host": email.get("smtp_host") or "",
        "notify_email_smtp_port": str(email.get("smtp_port") or 465),
        "notify_email_smtp_user": email.get("smtp_user") or "",
        "notify_email_smtp_pass": "",
        "notify_email_smtp_from_name": email.get("smtp_from_name") or "Webhook Hub",
        "notify_mg_api_base": mg.get("api_base") or MAIL_GATEWAY_DEFAULT_BASE,
        "notify_mg_api_key": "",
        "notify_mg_to": mg.get("to") or "",
        "notify_mg_subject_prefix": mg.get("subject_prefix") or "",
        "notify_mg_from": mg.get("from") or "",
        "notify_pp_token": "",
        "notify_pp_topic": pp.get("topic") or "",
        "notify_pp_template": pp.get("template") or "txt",
        "notify_xt_token": "",
        "notify_xt_api_base": (
            xt.get("api_base")
            if xt.get("api_base") and str(xt.get("api_base")).rstrip("/") not in ("https://wx.xtuis.cn", "http://wx.xtuis.cn")
            else XXTUI_DEFAULT_BASE
        ),
        "notify_xt_channel": xt.get("channel") or "",
        "notify_feishu_url": "",
        "notify_feishu_secret": "",
        "notify_wecom_url": "",
        "notify_dingtalk_url": "",
        "notify_dingtalk_secret": "",
        "notify_bark_server": bark.get("server") or "https://api.day.app",
        "notify_bark_key": "",
        "notify_bark_group": bark.get("group") or "",
        "notify_sc_key": "",
        "notify_sc_api_base": sc.get("api_base") or "https://sctapi.ftqq.com",
        "notify_gotify_server": gotify.get("server") or "",
        "notify_gotify_token": "",
        "notify_gotify_priority": str(gotify.get("priority") if gotify.get("priority") is not None else 5),
        "notify_ntfy_server": ntfy.get("server") or "https://ntfy.sh",
        "notify_ntfy_topic": ntfy.get("topic") or "",
        "notify_ntfy_token": "",
        "notify_ntfy_priority": str(ntfy.get("priority") if ntfy.get("priority") is not None else 3),
        "notify_tg_token": "",
        "notify_tg_chat_id": tg.get("chat_id") or "",
        "notify_tg_api_base": tg.get("api_base") or "https://api.telegram.org",
        "notify_discord_url": "",
        "notify_onebot_api_base": ob.get("api_base") or "http://127.0.0.1:3000",
        "notify_onebot_token": "",
        "notify_onebot_user_id": str(ob.get("user_id") or ""),
        "notify_onebot_group_id": str(ob.get("group_id") or ""),
    }


def _submitted_task_values(form) -> dict:
    types = form.getlist("cond_type")
    paths = form.getlist("cond_path")
    values = form.getlist("cond_value")
    conditions = []
    for idx in range(max(len(types), len(paths), len(values))):
        conditions.append(
            {
                "type": str(types[idx] if idx < len(types) else "keyword"),
                "path": str(paths[idx] if idx < len(paths) else "").strip(),
                "value": str(values[idx] if idx < len(values) else "").strip(),
            }
        )
    notify_types = []
    for raw in form.getlist("notify_types"):
        value = str(raw or "").strip()
        if value in CHANNEL_TYPES and value not in notify_types:
            notify_types.append(value)

    result = {
        "title": str(form.get("title") or "").strip(),
        "name": str(form.get("name") or "").strip(),
        "enabled": form.get("enabled") in ("1", "on", "true"),
        "cron_expr": str(form.get("cron_expr") or "").strip(),
        "scope_type": str(form.get("scope_type") or "today"),
        "day_start_hour": str(form.get("day_start_hour") or "4").strip(),
        "scope_hours": str(form.get("scope_hours") or "24").strip(),
        "scope_minutes": str(form.get("scope_minutes") or "10").strip(),
        "condition_logic": str(form.get("condition_logic") or "all"),
        "notify_when": str(form.get("notify_when") or "matched"),
        "conditions": conditions,
        "notify_types": notify_types,
    }
    for field in NOTIFIER_FORM_FIELDS:
        result[field] = str(form.get(field) or "").strip()
    result["notify_webhook_method"] = result["notify_webhook_method"].upper() or "POST"
    result["notify_webhook_content_type"] = result["notify_webhook_content_type"] or "application/json"
    result["notify_email_smtp_port"] = result["notify_email_smtp_port"] or "465"
    result["notify_email_smtp_from_name"] = result["notify_email_smtp_from_name"] or "Webhook Hub"
    result["notify_mg_api_base"] = result["notify_mg_api_base"] or MAIL_GATEWAY_DEFAULT_BASE
    result["notify_pp_template"] = result["notify_pp_template"] or "txt"
    result["notify_xt_api_base"] = result["notify_xt_api_base"] or XXTUI_DEFAULT_BASE
    result["notify_bark_server"] = result["notify_bark_server"] or "https://api.day.app"
    result["notify_sc_api_base"] = result["notify_sc_api_base"] or "https://sctapi.ftqq.com"
    result["notify_gotify_priority"] = result["notify_gotify_priority"] or "5"
    result["notify_ntfy_server"] = result["notify_ntfy_server"] or "https://ntfy.sh"
    result["notify_ntfy_priority"] = result["notify_ntfy_priority"] or "3"
    result["notify_tg_api_base"] = result["notify_tg_api_base"] or "https://api.telegram.org"
    result["notify_onebot_api_base"] = result["notify_onebot_api_base"] or "http://127.0.0.1:3000"
    return result


def _parse_and_validate_notifiers(values: dict, existing: dict | None, errors: list[str]) -> list[dict]:
    selected = values.get("notify_types") or []
    existing_by_type = {
        n.get("type"): (n.get("config") or {})
        for n in ((existing or {}).get("notifiers") or [])
        if isinstance(n, dict)
    }
    notifiers: list[dict] = []
    for ctype in CHANNEL_TYPES:
        if ctype not in selected:
            continue
        old = existing_by_type.get(ctype) or {}
        if ctype == "webhook":
            url = values.get("notify_webhook_url") or ""
            method = (values.get("notify_webhook_method") or "POST").upper()
            if not (url.startswith("http://") or url.startswith("https://")):
                errors.append("Webhook 地址需以 http:// 或 https:// 开头。")
            if method not in ("POST", "GET"):
                errors.append("Webhook 请求方法只支持 POST 或 GET。")
            notifiers.append({
                "type": "webhook",
                "config": {
                    "url": url,
                    "method": method,
                    "headers": values.get("notify_webhook_headers") or "",
                    "body_template": values.get("notify_webhook_body_template") or "",
                    "content_type": values.get("notify_webhook_content_type") or "application/json",
                },
            })
        elif ctype == "websocket":
            url = values.get("notify_ws_url") or ""
            if not (url.startswith("ws://") or url.startswith("wss://")):
                errors.append("WebSocket 地址需以 ws:// 或 wss:// 开头。")
            notifiers.append({
                "type": "websocket",
                "config": {"url": url, "headers": values.get("notify_ws_headers") or ""},
            })
        elif ctype == "email":
            to = values.get("notify_email_to") or ""
            smtp_host = values.get("notify_email_smtp_host") or ""
            smtp_user = values.get("notify_email_smtp_user") or ""
            smtp_pass = values.get("notify_email_smtp_pass") or str(old.get("smtp_password") or "")
            smtp_from_name = values.get("notify_email_smtp_from_name") or "Webhook Hub"
            try:
                smtp_port = int(values.get("notify_email_smtp_port") or "465")
            except (TypeError, ValueError):
                smtp_port = -1
            if not to:
                errors.append("邮箱通知至少填写一个收件人。")
            elif "@" not in to:
                errors.append("邮箱收件人格式不正确。")
            if not smtp_host:
                errors.append("邮箱通知需要填写 SMTP 服务器（如 smtp.163.com）。")
            elif "://" in smtp_host or any(ch.isspace() for ch in smtp_host):
                errors.append("SMTP 服务器只需填写主机名，例如 smtp.163.com。")
            if smtp_port < 1 or smtp_port > 65535:
                errors.append("SMTP 端口需为 1~65535 的整数，例如 465。")
            if not smtp_user:
                errors.append("邮箱通知需要填写 SMTP 账号。")
            if not smtp_pass:
                errors.append("邮箱通知需要填写 SMTP 授权码/密码。")
            notifiers.append({
                "type": "email",
                "config": {
                    "to": to,
                    "subject_prefix": values.get("notify_email_subject_prefix") or "",
                    "smtp_host": smtp_host,
                    "smtp_port": smtp_port if smtp_port > 0 else 465,
                    "smtp_user": smtp_user,
                    "smtp_password": smtp_pass,
                    "smtp_from_name": smtp_from_name,
                },
            })
        elif ctype == "mail_gateway":
            to = values.get("notify_mg_to") or ""
            api_base = (values.get("notify_mg_api_base") or MAIL_GATEWAY_DEFAULT_BASE).strip().rstrip("/")
            api_key = values.get("notify_mg_api_key") or str(old.get("api_key") or "")
            from_addr = (values.get("notify_mg_from") or "").strip()
            if not to:
                errors.append("邮件网关通知至少填写一个收件人。")
            elif "@" not in to:
                errors.append("邮件网关收件人格式不正确。")
            if not (api_base.startswith("http://") or api_base.startswith("https://")):
                errors.append("邮件网关地址需以 http:// 或 https:// 开头（例如 http://host.docker.internal:18765）。")
            if not api_key:
                errors.append("邮件网关通知需要填写调用密钥（在邮件网关「接入」页新建，mgw_ 开头）。")
            if from_addr and "@" not in from_addr:
                errors.append("发件邮箱格式不正确（留空表示由邮件网关自动均衡）。")
            notifiers.append({
                "type": "mail_gateway",
                "config": {
                    "api_base": api_base,
                    "api_key": api_key,
                    "to": to,
                    "subject_prefix": values.get("notify_mg_subject_prefix") or "",
                    "from": from_addr,
                },
            })
        elif ctype == "pushplus":
            token = values.get("notify_pp_token") or str(old.get("token") or "")
            if not token:
                errors.append("PushPlus 通知需要填写 token。")
            template = values.get("notify_pp_template") or "txt"
            if template not in ("txt", "html", "markdown"):
                errors.append("PushPlus 模板只支持 txt / html / markdown。")
            notifiers.append({
                "type": "pushplus",
                "config": {
                    "token": token,
                    "topic": values.get("notify_pp_topic") or "",
                    "template": template,
                },
            })
        elif ctype == "xxtui":
            token = values.get("notify_xt_token") or str(old.get("token") or "")
            if not token:
                errors.append("XXTUI 通知需要填写 API Key（专属 URL 中 xxtui/ 后面的部分）。")
            api_base = values.get("notify_xt_api_base") or XXTUI_DEFAULT_BASE
            if not (api_base.startswith("http://") or api_base.startswith("https://")):
                errors.append("XXTUI 服务地址需以 http:// 或 https:// 开头。")
            channel = values.get("notify_xt_channel") or ""
            if channel and channel not in XXTUI_CHANNELS:
                errors.append("XXTUI 推送通道无效。")
            notifiers.append({
                "type": "xxtui",
                "config": {
                    "token": token,
                    "api_base": api_base,
                    "channel": channel,
                },
            })
        elif ctype == "feishu":
            url = values.get("notify_feishu_url") or str(old.get("webhook_url") or "")
            if not (url.startswith("http://") or url.startswith("https://")):
                errors.append("飞书机器人 Webhook 地址需以 http:// 或 https:// 开头。")
            secret = values.get("notify_feishu_secret") or str(old.get("secret") or "")
            notifiers.append({
                "type": "feishu",
                "config": {"webhook_url": url, "secret": secret},
            })
        elif ctype == "wecom":
            url = values.get("notify_wecom_url") or str(old.get("webhook_url") or "")
            if not (url.startswith("http://") or url.startswith("https://")):
                errors.append("企业微信机器人 Webhook 地址需以 http:// 或 https:// 开头。")
            notifiers.append({
                "type": "wecom",
                "config": {"webhook_url": url},
            })
        elif ctype == "dingtalk":
            url = values.get("notify_dingtalk_url") or str(old.get("webhook_url") or "")
            if not (url.startswith("http://") or url.startswith("https://")):
                errors.append("钉钉机器人 Webhook 地址需以 http:// 或 https:// 开头。")
            secret = values.get("notify_dingtalk_secret") or str(old.get("secret") or "")
            notifiers.append({
                "type": "dingtalk",
                "config": {"webhook_url": url, "secret": secret},
            })
        elif ctype == "bark":
            server = values.get("notify_bark_server") or "https://api.day.app"
            if not (server.startswith("http://") or server.startswith("https://")):
                errors.append("Bark 服务器地址需以 http:// 或 https:// 开头。")
            key = values.get("notify_bark_key") or str(old.get("key") or "")
            if not key:
                errors.append("Bark 通知需要填写设备 Key。")
            notifiers.append({
                "type": "bark",
                "config": {
                    "server": server.rstrip("/"),
                    "key": key,
                    "group": values.get("notify_bark_group") or "",
                },
            })
        elif ctype == "serverchan":
            sendkey = values.get("notify_sc_key") or str(old.get("sendkey") or "")
            if not sendkey:
                errors.append("Server酱通知需要填写 SendKey。")
            api_base = values.get("notify_sc_api_base") or "https://sctapi.ftqq.com"
            if not (api_base.startswith("http://") or api_base.startswith("https://")):
                errors.append("Server酱接口地址需以 http:// 或 https:// 开头。")
            notifiers.append({
                "type": "serverchan",
                "config": {"sendkey": sendkey, "api_base": api_base.rstrip("/")},
            })
        elif ctype == "gotify":
            server = values.get("notify_gotify_server") or ""
            if not (server.startswith("http://") or server.startswith("https://")):
                errors.append("Gotify 服务器地址需以 http:// 或 https:// 开头（如 https://gotify.example.com）。")
            token = values.get("notify_gotify_token") or str(old.get("token") or "")
            if not token:
                errors.append("Gotify 通知需要填写应用 Token。")
            try:
                priority = int(values.get("notify_gotify_priority") or "5")
            except (TypeError, ValueError):
                priority = -1
            if priority < 0 or priority > 10:
                errors.append("Gotify 优先级需为 0~10 的整数。")
            notifiers.append({
                "type": "gotify",
                "config": {
                    "server": server.rstrip("/"),
                    "token": token,
                    "priority": priority if priority >= 0 else 5,
                },
            })
        elif ctype == "ntfy":
            server = values.get("notify_ntfy_server") or "https://ntfy.sh"
            if not (server.startswith("http://") or server.startswith("https://")):
                errors.append("ntfy 服务器地址需以 http:// 或 https:// 开头。")
            topic = values.get("notify_ntfy_topic") or ""
            if not topic:
                errors.append("ntfy 通知需要填写 Topic。")
            token = values.get("notify_ntfy_token") or str(old.get("token") or "")
            try:
                priority = int(values.get("notify_ntfy_priority") or "3")
            except (TypeError, ValueError):
                priority = -1
            if priority < 1 or priority > 5:
                errors.append("ntfy 优先级需为 1~5 的整数。")
            notifiers.append({
                "type": "ntfy",
                "config": {
                    "server": server.rstrip("/"),
                    "topic": topic,
                    "token": token,
                    "priority": priority if priority >= 1 else 3,
                },
            })
        elif ctype == "telegram":
            token = values.get("notify_tg_token") or str(old.get("bot_token") or "")
            if not token:
                errors.append("Telegram 通知需要填写 Bot Token。")
            chat_id = values.get("notify_tg_chat_id") or ""
            if not chat_id:
                errors.append("Telegram 通知需要填写 Chat ID。")
            api_base = values.get("notify_tg_api_base") or "https://api.telegram.org"
            if not (api_base.startswith("http://") or api_base.startswith("https://")):
                errors.append("Telegram API 地址需以 http:// 或 https:// 开头。")
            notifiers.append({
                "type": "telegram",
                "config": {
                    "bot_token": token,
                    "chat_id": chat_id,
                    "api_base": api_base.rstrip("/"),
                },
            })
        elif ctype == "discord":
            url = values.get("notify_discord_url") or str(old.get("webhook_url") or "")
            if not (url.startswith("http://") or url.startswith("https://")):
                errors.append("Discord Webhook 地址需以 http:// 或 https:// 开头。")
            notifiers.append({
                "type": "discord",
                "config": {"webhook_url": url},
            })
        elif ctype == "onebot":
            api_base = values.get("notify_onebot_api_base") or "http://127.0.0.1:3000"
            if not (api_base.startswith("http://") or api_base.startswith("https://")):
                errors.append("OneBot API 地址需以 http:// 或 https:// 开头。")
            token = values.get("notify_onebot_token") or str(old.get("token") or "")
            user_id = values.get("notify_onebot_user_id") or ""
            group_id = values.get("notify_onebot_group_id") or ""
            if not user_id and not group_id:
                errors.append("OneBot 通知需至少填写 QQ 号或群号。")
            notifiers.append({
                "type": "onebot",
                "config": {
                    "api_base": api_base.rstrip("/"),
                    "token": token,
                    "user_id": user_id,
                    "group_id": group_id,
                },
            })
    if not selected:
        errors.append("请至少配置一种通知渠道。")
    return notifiers


def _parse_and_validate_task(form, existing: dict | None, titles: list[dict]):
    values = _submitted_task_values(form)
    errors: list[str] = []
    title = values["title"]
    if not any(t.get("title") == title for t in titles):
        errors.append("请选择一个有效的会话。")
    if not values["name"] or len(values["name"]) > 80:
        errors.append("任务名称必填，最多 80 个字符。")

    cron_ok, cron_errors = validate_cron_expr(values["cron_expr"])
    if not cron_ok:
        errors.extend(cron_errors)

    scope_type = values["scope_type"]
    if scope_type not in SCOPE_TYPES:
        errors.append("查询范围无效。")
    try:
        day_start_hour = int(values["day_start_hour"])
    except ValueError:
        day_start_hour = -1
    if day_start_hour < 0 or day_start_hour > 23:
        errors.append("业务日起点小时需为 0~23 的整数。")
    try:
        scope_hours = int(values["scope_hours"])
    except ValueError:
        scope_hours = -1
    if scope_hours < 1 or scope_hours > 8760:
        errors.append("回溯小时数需为 1~8760 的整数。")
    try:
        scope_minutes = int(values["scope_minutes"])
    except ValueError:
        scope_minutes = -1
    if scope_type == "recent_min" and (scope_minutes < 1 or scope_minutes > 10080):
        errors.append("回溯分钟数需为 1~10080 的整数。")

    logic = values["condition_logic"]
    if logic not in ("all", "any"):
        errors.append("条件组合方式无效。")
    notify_when = values["notify_when"]
    if notify_when not in NOTIFY_WHEN:
        errors.append("通知时机无效。")

    conditions: list[dict] = []
    path_re = re.compile(r"^[A-Za-z0-9_.\-]+$")
    for idx, cond in enumerate(values["conditions"], start=1):
        ctype = cond.get("type") or "keyword"
        path = cond.get("path") or ""
        value = cond.get("value") or ""
        if not path and not value:
            continue  # 忽略空行
        if ctype not in CONDITION_TYPES:
            errors.append(f"第 {idx} 个条件类型无效。")
            continue
        if ctype == "keyword":
            if not value:
                errors.append(f"第 {idx} 个条件缺少要匹配的文字。")
                continue
            conditions.append({"type": "keyword", "path": "", "value": value})
        else:
            if not path or not path_re.match(path):
                errors.append(f"第 {idx} 个条件的字段路径无效（示例：event 或 data.result）。")
                continue
            if not value:
                errors.append(f"第 {idx} 个条件缺少比较值。")
                continue
            conditions.append({"type": ctype, "path": path, "value": value})
        if len(conditions) > 20:
            errors.append("单个任务最多设置 20 个条件。")
            break

    notifiers = _parse_and_validate_notifiers(values, existing, errors)

    data = {
        "title": title,
        "name": values["name"],
        "enabled": values["enabled"],
        "cron_expr": "\n".join(split_cron_lines(values["cron_expr"])),
        "scope_type": scope_type,
        "day_start_hour": day_start_hour if day_start_hour >= 0 else 4,
        "scope_hours": scope_hours if scope_hours >= 1 else 24,
        "scope_minutes": scope_minutes if scope_type == "recent_min" else None,
        "condition_logic": logic,
        "conditions": conditions,
        "notify_when": notify_when,
        "notifiers": notifiers,
    }
    return data, errors


def _existing_token_masks(task: dict | None) -> dict[str, str]:
    masks = {
        "pushplus": "", "xxtui": "", "email": "", "mail_gateway": "",
        "feishu_url": "", "wecom_url": "", "dingtalk_url": "", "discord_url": "",
        "feishu_secret": "", "dingtalk_secret": "",
        "bark_key": "", "serverchan_key": "",
        "gotify_token": "", "ntfy_token": "",
        "telegram_token": "", "onebot_token": "",
    }
    secret_map = {
        "email": [("email", "smtp_password")],
        "mail_gateway": [("mail_gateway", "api_key")],
        "pushplus": [("pushplus", "token")],
        "xxtui": [("xxtui", "token")],
        "feishu": [("feishu_url", "webhook_url"), ("feishu_secret", "secret")],
        "wecom": [("wecom_url", "webhook_url")],
        "dingtalk": [("dingtalk_url", "webhook_url"), ("dingtalk_secret", "secret")],
        "bark": [("bark_key", "key")],
        "serverchan": [("serverchan_key", "sendkey")],
        "gotify": [("gotify_token", "token")],
        "ntfy": [("ntfy_token", "token")],
        "telegram": [("telegram_token", "bot_token")],
        "discord": [("discord_url", "webhook_url")],
        "onebot": [("onebot_token", "token")],
    }
    for notifier in (task or {}).get("notifiers") or []:
        if not isinstance(notifier, dict):
            continue
        ctype = notifier.get("type")
        if ctype in secret_map:
            cfg = notifier.get("config") or {}
            for key_name, field_name in secret_map[ctype]:
                masks[key_name] = _mask(cfg.get(field_name))
    return masks


def _render_task_form(
    request: Request,
    session: dict,
    *,
    mode: str,
    row: dict | None,
    values: dict,
    titles: list[dict],
    errors: list[str] | None = None,
    status_code: int = 200,
):
    cron_preview = None
    cron_ok, _cron_errors = validate_cron_expr(values.get("cron_expr"))
    if cron_ok:
        cron_preview = _schedule_preview(values.get("cron_expr"), enabled=bool(values.get("enabled")))
    context = {
        "active": "tasks",
        "session": session,
        "notice": None,
        "error": None,
        "errors": errors or [],
        "mode": mode,
        "row": row,
        "values": values,
        "titles": titles,
        "channel_types": CHANNEL_TYPES,
        "xxtui_channels": XXTUI_CHANNELS,
        "condition_types": CONDITION_TYPES,
        "scope_types": SCOPE_TYPES,
        "notify_when_options": NOTIFY_WHEN,
        "form_action": "/admin/tasks/new" if mode == "new" else f"/admin/tasks/{row['id']}/edit",
        "existing_tokens": _existing_token_masks(row),
        "cron_preview": cron_preview,
    }
    return templates.TemplateResponse(request, "task_form.html", context, status_code=status_code)


def _schedule_preview(cron_expr: str | None, now: datetime | None = None, enabled: bool = True) -> dict:
    """生成 cron 中文解读、下次运行与后续 5 次运行时间。"""
    base_now = now or now_naive()
    details = describe_cron_lines(cron_expr)
    next_runs = next_run_times(cron_expr, count=5, now=base_now) if enabled else []
    interval_text = ""
    if len(next_runs) >= 2:
        interval_text = humanize_duration(next_runs[1] - next_runs[0])
    row_details: list[dict] = []
    for d in details:
        item = dict(d)
        expr = item.get("expr") or ""
        row_next = next_run_times(expr, count=1, now=base_now) if (enabled and expr) else []
        item["next_run_at"] = row_next[0] if row_next else None
        item["next_run_relative"] = describe_relative_time(row_next[0], base_now) if row_next else ""
        row_details.append(item)
    return {
        "details": row_details,
        "next_runs": next_runs,
        "next_run_at": next_runs[0] if next_runs else None,
        "next_run_relative": describe_relative_time(next_runs[0], base_now) if next_runs else "",
        "interval_text": interval_text,
    }


def _enrich_task(task: dict, title_map: dict) -> dict:
    item = dict(task)
    session = title_map.get(task.get("title") or "") or {}
    item["session_name"] = session.get("display_name") or task.get("title") or ""
    item["cron_lines"] = split_cron_lines(task.get("cron_expr"))
    item["condition_summary"] = describe_conditions(task)
    item["scope_summary"] = describe_scope(task)
    item["notifier_summary"] = describe_notifiers(task.get("notifiers") or [])
    item["notifier_count"] = len(task.get("notifiers") or [])
    item["last_status_label"] = TASK_STATUS_LABELS.get(task.get("last_status") or "", task.get("last_status") or "尚未运行")
    item["last_run_at"] = task.get("last_run_at")
    item["schedule"] = _schedule_preview(task.get("cron_expr"), enabled=bool(task.get("enabled", True)))
    return item


@router.get("/admin/tasks", response_class=HTMLResponse)
async def tasks_page(request: Request, source: str = "", notice: str = "", result: str = "", ok: str = "", detail: str = ""):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    store = request.app.state.store
    source = (source or "").strip()
    titles: list[dict] = []
    tasks: list[dict] = []
    error_text = None
    try:
        titles = store.list_titles()
        tasks = store.list_tasks()
    except Exception as exc:  # noqa: BLE001
        log.error("读取定时任务失败: %s", exc)
        error_text = "数据库暂时不可用，请稍后重试。"
    if source:
        tasks = [t for t in tasks if t.get("title") == source]
    title_map = {t["title"]: t for t in titles}
    rows = [_enrich_task(t, title_map) for t in tasks]

    notice_text = NOTICES.get(notice)
    if notice == "ran":
        label = TASK_STATUS_LABELS.get(result or "", result or "已运行")
        notice_text = f"任务已运行：{label}。{detail or ''}".strip()
    if notice == "task_ran_error":
        error_text = f"任务运行失败：{detail}" if detail else "任务运行失败。"
    if notice == "tested":
        if ok == "1":
            notice_text = "测试通知已发送，请检查接收端。"
            if detail:
                notice_text += f"（部分失败：{detail}）"
        else:
            error_text = f"测试通知发送失败：{detail}" if detail else "测试通知发送失败。"

    return templates.TemplateResponse(
        request,
        "tasks.html",
        {
            "active": "tasks",
            "session": session,
            "notice": notice_text,
            "error": error_text,
            "tasks": rows,
            "titles": titles,
            "source": source,
            "total_tasks": len(rows),
        },
    )


@router.get("/admin/channels")
async def legacy_channels_redirect(request: Request):
    """旧版全局通知渠道入口已合并到每条定时任务里。"""
    return RedirectResponse(url="/admin/tasks", status_code=303)


@router.get("/admin/tasks/new", response_class=HTMLResponse)
async def task_new_page(request: Request, title: str = ""):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    store = request.app.state.store
    try:
        titles = store.list_titles()
    except Exception as exc:  # noqa: BLE001
        log.error("读取任务表单数据失败: %s", exc)
        titles = []
    values = _task_values()
    if title and any(t.get("title") == title for t in titles):
        values["title"] = title
    return _render_task_form(request, session, mode="new", row=None, values=values, titles=titles)


@router.post("/admin/tasks/new", response_class=HTMLResponse)
async def task_new_submit(request: Request):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    form = await request.form()
    if not verify_csrf(session, str(form.get("csrf_token") or "")):
        return _forbidden_page()
    store = request.app.state.store
    try:
        titles = store.list_titles()
    except Exception as exc:  # noqa: BLE001
        log.error("读取任务表单数据失败: %s", exc)
        titles = []
    data, errors = _parse_and_validate_task(form, None, titles)
    values = _submitted_task_values(form)
    if errors:
        return _render_task_form(
            request, session, mode="new", row=None, values=values,
            titles=titles, errors=errors, status_code=400,
        )
    try:
        store.create_task(data)
    except Exception as exc:  # noqa: BLE001
        log.error("创建定时任务失败: %s", exc)
        return _render_task_form(
            request, session, mode="new", row=None, values=values,
            titles=titles, errors=["保存失败：数据库暂时不可用，请稍后重试。"], status_code=503,
        )
    log.info("管理后台创建定时任务 %s（会话 %s，操作人 %s）", data["name"], data["title"], session.get("u"))
    return RedirectResponse(url="/admin/tasks?notice=task_created", status_code=303)


@router.get("/admin/tasks/{task_id}/edit", response_class=HTMLResponse)
async def task_edit_page(request: Request, task_id: int):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    store = request.app.state.store
    try:
        row = store.get_task(task_id)
        titles = store.list_titles()
    except Exception as exc:  # noqa: BLE001
        log.error("读取定时任务 %s 失败: %s", task_id, exc)
        return RedirectResponse(url="/admin/tasks", status_code=303)
    if not row:
        return RedirectResponse(url="/admin/tasks", status_code=303)
    return _render_task_form(
        request, session, mode="edit", row=row, values=_task_values(row), titles=titles
    )


@router.post("/admin/tasks/{task_id}/edit", response_class=HTMLResponse)
async def task_edit_submit(request: Request, task_id: int):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    form = await request.form()
    if not verify_csrf(session, str(form.get("csrf_token") or "")):
        return _forbidden_page()
    store = request.app.state.store
    try:
        existing = store.get_task(task_id)
        titles = store.list_titles()
    except Exception as exc:  # noqa: BLE001
        log.error("读取定时任务 %s 失败: %s", task_id, exc)
        return RedirectResponse(url="/admin/tasks", status_code=303)
    if not existing:
        return RedirectResponse(url="/admin/tasks", status_code=303)
    data, errors = _parse_and_validate_task(form, existing, titles)
    values = _submitted_task_values(form)
    if errors:
        return _render_task_form(
            request, session, mode="edit", row=existing, values=values,
            titles=titles, errors=errors, status_code=400,
        )
    try:
        store.update_task(task_id, data)
    except Exception as exc:  # noqa: BLE001
        log.error("更新定时任务 %s 失败: %s", task_id, exc)
        return _render_task_form(
            request, session, mode="edit", row=existing, values=values,
            titles=titles, errors=["保存失败：数据库暂时不可用，请稍后重试。"], status_code=503,
        )
    log.info("管理后台更新定时任务 %s（操作人 %s）", data["name"], session.get("u"))
    return RedirectResponse(url="/admin/tasks?notice=task_saved", status_code=303)


@router.post("/admin/tasks/{task_id}/delete")
async def task_delete(request: Request, task_id: int, csrf_token: str = ""):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or csrf_token)
    if not verify_csrf(session, csrf_token):
        return _forbidden_page()
    store = request.app.state.store
    try:
        row = store.get_task(task_id)
        store.delete_task(task_id)
    except Exception as exc:  # noqa: BLE001
        log.error("删除定时任务 %s 失败: %s", task_id, exc)
        return RedirectResponse(url="/admin/tasks", status_code=303)
    log.info("管理后台删除定时任务 %s（操作人 %s）", row["name"] if row else task_id, session.get("u"))
    return RedirectResponse(url="/admin/tasks?notice=task_deleted", status_code=303)


@router.post("/admin/tasks/{task_id}/toggle")
async def task_toggle(request: Request, task_id: int, csrf_token: str = ""):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or csrf_token)
    if not verify_csrf(session, csrf_token):
        return _forbidden_page()
    store = request.app.state.store
    try:
        row = store.get_task(task_id)
        if row:
            data = dict(row)
            data["enabled"] = not bool(row.get("enabled"))
            store.update_task(task_id, data)
    except Exception as exc:  # noqa: BLE001
        log.error("切换定时任务 %s 状态失败: %s", task_id, exc)
    return RedirectResponse(url="/admin/tasks?notice=task_saved", status_code=303)


@router.get("/admin/tasks/{task_id}/logs", response_class=HTMLResponse)
async def task_logs_page(request: Request, task_id: int, status: str = "", page: int = 1):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    store = request.app.state.store
    try:
        task = store.get_task(task_id)
    except Exception as exc:  # noqa: BLE001
        log.error("读取定时任务 %s 失败: %s", task_id, exc)
        return RedirectResponse(url="/admin/tasks", status_code=303)
    if not task:
        return RedirectResponse(url="/admin/tasks", status_code=303)

    status = (status or "").strip()
    if status not in TASK_STATUS_LABELS:
        status = ""
    try:
        page = max(1, int(page or 1))
    except (TypeError, ValueError):
        page = 1

    error_text = None
    logs: list[dict] = []
    total = 0
    try:
        lister = getattr(store, "list_task_run_logs", None)
        if callable(lister):
            logs, total = lister(task_id, status=status or None, page=page, per_page=20)
        else:
            logs, total = [], 0
    except Exception as exc:  # noqa: BLE001
        log.error("读取定时任务 %s 运行日志失败: %s", task_id, exc)
        error_text = "数据库暂时不可用，请稍后重试。"

    total_pages = max(1, math.ceil(total / 20)) if total else 1
    if page > total_pages and total > 0:
        page = total_pages

    for item in logs:
        item["status_label"] = TASK_STATUS_LABELS.get(item.get("status") or "", item.get("status") or "")
        item["trigger_label"] = TASK_TRIGGER_LABELS.get(item.get("trigger_type") or "", item.get("trigger_type") or "")
    task["cron_lines"] = split_cron_lines(task.get("cron_expr"))
    task["last_status_label"] = TASK_STATUS_LABELS.get(task.get("last_status") or "", task.get("last_status") or "尚未运行")

    base = f"/admin/tasks/{task_id}/logs"
    status_chips = [{
        "label": "全部",
        "value": "",
        "url": base,
        "active": not status,
    }]
    for value, label in TASK_STATUS_LABELS.items():
        status_chips.append({
            "label": label,
            "value": value,
            "url": f"{base}?{urlencode({'status': value})}",
            "active": status == value,
        })
    prev_url = f"{base}?{urlencode({'status': status, 'page': page - 1})}" if page > 1 else None
    next_url = f"{base}?{urlencode({'status': status, 'page': page + 1})}" if page < total_pages else None

    return templates.TemplateResponse(
        request,
        "task_logs.html",
        {
            "active": "tasks",
            "session": session,
            "notice": None,
            "error": error_text,
            "task": task,
            "logs": logs,
            "total": total,
            "page": page,
            "total_pages": total_pages,
            "status": status,
            "status_chips": status_chips,
            "prev_url": prev_url,
            "next_url": next_url,
        },
    )


@router.post("/admin/tasks/{task_id}/run")
async def task_run_now(request: Request, task_id: int, csrf_token: str = ""):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or csrf_token)
    if not verify_csrf(session, csrf_token):
        return _forbidden_page()
    store = request.app.state.store
    settings = request.app.state.settings
    try:
        task = store.get_task(task_id)
    except Exception as exc:  # noqa: BLE001
        log.error("读取定时任务 %s 失败: %s", task_id, exc)
        return RedirectResponse(
            url="/admin/tasks?notice=task_ran_error&detail=" + quote("读取任务失败")[:300],
            status_code=303,
        )
    if not task:
        return RedirectResponse(url="/admin/tasks", status_code=303)
    result = await asyncio.to_thread(lambda: run_task(store, settings, task, manual=True))
    query = urlencode(
        {"notice": "ran", "result": result.get("status") or "", "detail": str(result.get("message") or "")[:300]}
    )
    return RedirectResponse(url=f"/admin/tasks?{query}", status_code=303)


@router.post("/admin/tasks/{task_id}/test-notify")
async def task_test_notify(request: Request, task_id: int, csrf_token: str = ""):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or csrf_token)
    if not verify_csrf(session, csrf_token):
        return _forbidden_page()
    store = request.app.state.store
    settings = request.app.state.settings
    try:
        task = store.get_task(task_id)
    except Exception as exc:  # noqa: BLE001
        log.error("读取定时任务 %s 失败: %s", task_id, exc)
        task = None
    if not task:
        return RedirectResponse(url="/admin/tasks", status_code=303)
    try:
        ok_count, failures = await asyncio.to_thread(send_test_task_notification, settings, task)
    except Exception as exc:  # noqa: BLE001
        log.warning("任务 %s 测试通知失败: %s", task_id, exc)
        query = urlencode({"notice": "tested", "ok": "0", "detail": str(exc)[:300]})
        return RedirectResponse(url=f"/admin/tasks?{query}", status_code=303)
    detail = f"成功 {ok_count} 条" + ("；" + "；".join(failures) if failures else "")
    query = urlencode({"notice": "tested", "ok": "1", "detail": detail})
    return RedirectResponse(url=f"/admin/tasks?{query}", status_code=303)