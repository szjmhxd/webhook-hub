"""Web 管理后台：会话定时任务与通知渠道管理。"""
from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..task_engine import (
    CHANNEL_TYPES,
    CONDITION_TYPES,
    NOTIFY_WHEN,
    SCOPE_TYPES,
    TASK_STATUS_LABELS,
    describe_conditions,
    describe_scope,
    run_task,
    send_test_notification,
    split_cron_lines,
    validate_cron_expr,
)
from ..web import templates
from ..web_auth import COOKIE_NAME, load_session, verify_csrf

log = logging.getLogger("webhook_hub.automation")

router = APIRouter()

NOTICES = {
    "task_created": "定时任务已创建。",
    "task_saved": "定时任务已保存。",
    "task_deleted": "定时任务已删除。",
    "channel_created": "通知渠道已创建。",
    "channel_saved": "通知渠道已保存。",
    "channel_deleted": "通知渠道已删除。",
}

CHANNEL_FORM_FIELDS = (
    "name", "type", "enabled",
    "wh_url", "wh_method", "wh_headers", "wh_body_template", "wh_content_type",
    "ws_url", "ws_headers",
    "email_to", "email_subject_prefix",
    "pp_token", "pp_topic", "pp_template",
    "xt_token", "xt_api_base", "xt_channel",
)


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


def _channel_config_summary(channel: dict) -> str:
    ctype = channel.get("type") or ""
    cfg = channel.get("config") or {}
    if ctype == "webhook":
        return f"{str(cfg.get('method') or 'POST').upper()} {cfg.get('url') or '未配置 URL'}"
    if ctype == "websocket":
        return str(cfg.get("url") or "未配置 URL")
    if ctype == "email":
        return f"收件人：{cfg.get('to') or '未配置'}"
    if ctype == "pushplus":
        topic = cfg.get("topic") or "无群组"
        return f"Token：{_mask(cfg.get('token'))} · 群组：{topic} · 模板：{cfg.get('template') or 'txt'}"
    if ctype == "xxtui":
        return f"Token：{_mask(cfg.get('token'))} · 通道：{cfg.get('channel') or '默认'} · {cfg.get('api_base') or 'https://wx.xtuis.cn'}"
    return ""


def _enrich_channel(channel: dict) -> dict:
    item = dict(channel)
    ctype = channel.get("type") or ""
    item["type_label"] = CHANNEL_TYPES.get(ctype, ctype)
    item["config_summary"] = _channel_config_summary(channel)
    return item


def _channel_values(channel: dict | None = None, submitted: dict | None = None) -> dict:
    if submitted is not None:
        return dict(submitted)
    row = channel or {}
    cfg = row.get("config") or {}
    return {
        "name": row.get("name") or "",
        "type": row.get("type") or "webhook",
        "enabled": bool(row.get("enabled", True)),
        "wh_url": cfg.get("url") if row.get("type") == "webhook" else "",
        "wh_method": cfg.get("method") if row.get("type") == "webhook" else "POST",
        "wh_headers": cfg.get("headers") if row.get("type") == "webhook" else "",
        "wh_body_template": cfg.get("body_template") if row.get("type") == "webhook" else "",
        "wh_content_type": cfg.get("content_type") if row.get("type") == "webhook" else "application/json",
        "ws_url": cfg.get("url") if row.get("type") == "websocket" else "",
        "ws_headers": cfg.get("headers") if row.get("type") == "websocket" else "",
        "email_to": cfg.get("to") if row.get("type") == "email" else "",
        "email_subject_prefix": cfg.get("subject_prefix") if row.get("type") == "email" else "",
        "pp_token": "",
        "pp_topic": cfg.get("topic") if row.get("type") == "pushplus" else "",
        "pp_template": cfg.get("template") if row.get("type") == "pushplus" else "txt",
        "xt_token": "",
        "xt_api_base": cfg.get("api_base") if row.get("type") == "xxtui" else "https://wx.xtuis.cn",
        "xt_channel": cfg.get("channel") if row.get("type") == "xxtui" else "",
    }


def _submitted_channel_values(form) -> dict:
    values = {}
    for key in CHANNEL_FORM_FIELDS:
        if key == "enabled":
            values[key] = form.get(key) in ("1", "on", "true")
        else:
            values[key] = str(form.get(key) or "").strip()
    for key in ("wh_method", "pp_template", "type"):
        if not values.get(key):
            values[key] = {"wh_method": "POST", "pp_template": "txt", "type": "webhook"}[key]
    values["wh_headers"] = str(form.get("wh_headers") or "").strip()
    values["wh_body_template"] = str(form.get("wh_body_template") or "").strip()
    values["ws_headers"] = str(form.get("ws_headers") or "").strip()
    return values


def _parse_and_validate_channel(form, existing: dict | None, all_channels: list[dict]) -> tuple[dict, list[str]]:
    values = _submitted_channel_values(form)
    errors: list[str] = []
    name = values["name"]
    ctype = values["type"]
    if not name or len(name) > 64:
        errors.append("渠道名称必填，最多 64 个字符。")
    elif any(c.get("name") == name and (not existing or c.get("id") != existing.get("id")) for c in all_channels):
        errors.append(f"渠道名称「{name}」已存在，请换一个名称。")
    if ctype not in CHANNEL_TYPES:
        errors.append("通知渠道类型无效。")

    old_cfg = existing.get("config") or {} if existing and existing.get("type") == ctype else {}
    config: dict = {}
    if ctype == "webhook":
        url = values["wh_url"]
        method = values["wh_method"].upper()
        if not (url.startswith("http://") or url.startswith("https://")):
            errors.append("Webhook URL 需以 http:// 或 https:// 开头。")
        if method not in ("POST", "GET"):
            errors.append("Webhook 请求方法只支持 POST 或 GET。")
        config = {
            "url": url,
            "method": method,
            "headers": values["wh_headers"],
            "body_template": values["wh_body_template"],
            "content_type": values["wh_content_type"] or "application/json",
        }
    elif ctype == "websocket":
        url = values["ws_url"]
        if not (url.startswith("ws://") or url.startswith("wss://")):
            errors.append("WebSocket URL 需以 ws:// 或 wss:// 开头。")
        config = {"url": url, "headers": values["ws_headers"]}
    elif ctype == "email":
        to = values["email_to"]
        if not to:
            errors.append("邮箱渠道至少填写一个收件人。")
        elif "@" not in to:
            errors.append("收件人邮箱格式不正确。")
        config = {"to": to, "subject_prefix": values["email_subject_prefix"]}
    elif ctype == "pushplus":
        token = values["pp_token"] or str(old_cfg.get("token") or "")
        if not token:
            errors.append("PushPlus 需要填写 token。")
        template = values["pp_template"] or "txt"
        if template not in ("txt", "html", "markdown"):
            errors.append("PushPlus 模板只支持 txt / html / markdown。")
        config = {"token": token, "topic": values["pp_topic"], "template": template}
    elif ctype == "xxtui":
        token = values["xt_token"] or str(old_cfg.get("token") or "")
        if not token:
            errors.append("XXTUI 需要填写 token（虾推啥 token）。")
        api_base = values["xt_api_base"] or "https://wx.xtuis.cn"
        if not (api_base.startswith("http://") or api_base.startswith("https://")):
            errors.append("XXTUI API 地址需以 http:// 或 https:// 开头。")
        config = {"token": token, "api_base": api_base, "channel": values["xt_channel"]}

    data = {"name": name, "type": ctype, "enabled": values["enabled"], "config": config}
    return data, errors


def _render_channel_form(
    request: Request,
    session: dict,
    *,
    mode: str,
    row: dict | None,
    values: dict,
    errors: list[str] | None = None,
    status_code: int = 200,
):
    old_cfg = (row or {}).get("config") or {}
    context = {
        "active": "channels",
        "session": session,
        "notice": None,
        "error": None,
        "errors": errors or [],
        "mode": mode,
        "row": row,
        "values": values,
        "form_action": "/admin/channels/new" if mode == "new" else f"/admin/channels/{row['id']}/edit",
        "channel_types": CHANNEL_TYPES,
        "existing_pp_token": _mask(old_cfg.get("token")) if row and row.get("type") == "pushplus" else "",
        "existing_xt_token": _mask(old_cfg.get("token")) if row and row.get("type") == "xxtui" else "",
    }
    return templates.TemplateResponse(request, "channel_form.html", context, status_code=status_code)


# ---------- 通知渠道 ----------
@router.get("/admin/channels", response_class=HTMLResponse)
async def channels_page(request: Request, notice: str = "", ok: str = "", detail: str = ""):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    store = request.app.state.store
    channels: list[dict] = []
    error_text = None
    try:
        channels = store.list_channels()
    except Exception as exc:  # noqa: BLE001
        log.error("读取通知渠道失败: %s", exc)
        error_text = "数据库暂时不可用，请稍后重试。"
    notice_text = NOTICES.get(notice)
    if notice == "tested":
        if ok == "1":
            notice_text = "测试通知已发送，请检查接收端。"
        else:
            error_text = f"测试通知发送失败：{detail}" if detail else "测试通知发送失败。"
    rows = [_enrich_channel(c) for c in channels]
    return templates.TemplateResponse(
        request,
        "channels.html",
        {
            "active": "channels",
            "session": session,
            "notice": notice_text,
            "error": error_text,
            "channels": rows,
        },
    )


@router.get("/admin/channels/new", response_class=HTMLResponse)
async def channel_new_page(request: Request):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    return _render_channel_form(request, session, mode="new", row=None, values=_channel_values())


@router.post("/admin/channels/new", response_class=HTMLResponse)
async def channel_new_submit(request: Request):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    form = await request.form()
    if not verify_csrf(session, str(form.get("csrf_token") or "")):
        return _forbidden_page()
    store = request.app.state.store
    try:
        all_channels = store.list_channels()
    except Exception as exc:  # noqa: BLE001
        log.error("读取通知渠道失败: %s", exc)
        all_channels = []
    data, errors = _parse_and_validate_channel(form, None, all_channels)
    values = _submitted_channel_values(form)
    if errors:
        return _render_channel_form(
            request, session, mode="new", row=None, values=values, errors=errors, status_code=400
        )
    try:
        store.create_channel(data)
    except Exception as exc:  # noqa: BLE001
        log.error("创建通知渠道失败: %s", exc)
        return _render_channel_form(
            request, session, mode="new", row=None, values=values,
            errors=["保存失败：数据库暂时不可用，请稍后重试。"], status_code=503,
        )
    log.info("管理后台创建通知渠道 %s（操作人 %s）", data["name"], session.get("u"))
    return RedirectResponse(url="/admin/channels?notice=channel_created", status_code=303)


@router.get("/admin/channels/{channel_id}/edit", response_class=HTMLResponse)
async def channel_edit_page(request: Request, channel_id: int):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    store = request.app.state.store
    try:
        row = store.get_channel(channel_id)
    except Exception as exc:  # noqa: BLE001
        log.error("读取通知渠道 %s 失败: %s", channel_id, exc)
        return RedirectResponse(url="/admin/channels", status_code=303)
    if not row:
        return RedirectResponse(url="/admin/channels", status_code=303)
    return _render_channel_form(request, session, mode="edit", row=row, values=_channel_values(row))


@router.post("/admin/channels/{channel_id}/edit", response_class=HTMLResponse)
async def channel_edit_submit(request: Request, channel_id: int):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    form = await request.form()
    if not verify_csrf(session, str(form.get("csrf_token") or "")):
        return _forbidden_page()
    store = request.app.state.store
    try:
        existing = store.get_channel(channel_id)
        all_channels = store.list_channels()
    except Exception as exc:  # noqa: BLE001
        log.error("读取通知渠道 %s 失败: %s", channel_id, exc)
        return RedirectResponse(url="/admin/channels", status_code=303)
    if not existing:
        return RedirectResponse(url="/admin/channels", status_code=303)
    data, errors = _parse_and_validate_channel(form, existing, all_channels)
    values = _submitted_channel_values(form)
    if errors:
        return _render_channel_form(
            request, session, mode="edit", row=existing, values=values, errors=errors, status_code=400
        )
    try:
        store.update_channel(channel_id, data)
    except Exception as exc:  # noqa: BLE001
        log.error("更新通知渠道 %s 失败: %s", channel_id, exc)
        return _render_channel_form(
            request, session, mode="edit", row=existing, values=values,
            errors=["保存失败：数据库暂时不可用，请稍后重试。"], status_code=503,
        )
    log.info("管理后台更新通知渠道 %s（操作人 %s）", data["name"], session.get("u"))
    return RedirectResponse(url="/admin/channels?notice=channel_saved", status_code=303)


@router.post("/admin/channels/{channel_id}/delete")
async def channel_delete(request: Request, channel_id: int, csrf_token: str = ""):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or csrf_token)
    if not verify_csrf(session, csrf_token):
        return _forbidden_page()
    store = request.app.state.store
    try:
        row = store.get_channel(channel_id)
        store.delete_channel(channel_id)
    except Exception as exc:  # noqa: BLE001
        log.error("删除通知渠道 %s 失败: %s", channel_id, exc)
        return RedirectResponse(url="/admin/channels", status_code=303)
    log.info("管理后台删除通知渠道 %s（操作人 %s）", row["name"] if row else channel_id, session.get("u"))
    return RedirectResponse(url="/admin/channels?notice=channel_deleted", status_code=303)


@router.post("/admin/channels/{channel_id}/toggle")
async def channel_toggle(request: Request, channel_id: int, csrf_token: str = ""):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or csrf_token)
    if not verify_csrf(session, csrf_token):
        return _forbidden_page()
    store = request.app.state.store
    try:
        row = store.get_channel(channel_id)
        if row:
            data = dict(row)
            data["enabled"] = not bool(row.get("enabled"))
            store.update_channel(channel_id, data)
    except Exception as exc:  # noqa: BLE001
        log.error("切换通知渠道 %s 状态失败: %s", channel_id, exc)
    return RedirectResponse(url="/admin/channels?notice=channel_saved", status_code=303)


@router.post("/admin/channels/{channel_id}/test")
async def channel_test(request: Request, channel_id: int, csrf_token: str = ""):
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
        channel = store.get_channel(channel_id)
    except Exception as exc:  # noqa: BLE001
        log.error("读取通知渠道 %s 失败: %s", channel_id, exc)
        channel = None
    if not channel:
        return RedirectResponse(url="/admin/channels?notice=tested&ok=0&detail=" + quote("渠道不存在"), status_code=303)
    try:
        await asyncio.to_thread(send_test_notification, settings, channel)
        return RedirectResponse(url="/admin/channels?notice=tested&ok=1", status_code=303)
    except Exception as exc:  # noqa: BLE001
        log.warning("测试通知渠道 %s 失败: %s", channel.get("name"), exc)
        return RedirectResponse(
            url="/admin/channels?notice=tested&ok=0&detail=" + quote(str(exc)[:300]),
            status_code=303,
        )


# ---------- 会话定时任务 ----------
def _task_values(task: dict | None = None, submitted: dict | None = None) -> dict:
    if submitted is not None:
        return dict(submitted)
    row = task or {}
    conditions = row.get("conditions") or []
    if not conditions:
        conditions = [{"type": "keyword", "path": "", "value": ""}]
    return {
        "title": row.get("title") or "",
        "name": row.get("name") or "",
        "enabled": bool(row.get("enabled", True)),
        "cron_expr": row.get("cron_expr") or "0 11 * * *",
        "scope_type": row.get("scope_type") or "today",
        "day_start_hour": str(row.get("day_start_hour") if row.get("day_start_hour") is not None else 4),
        "scope_hours": str(row.get("scope_hours") or 24),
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
        "channel_ids": [str(cid) for cid in (row.get("channel_ids") or [])],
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
    channel_ids = []
    for raw in form.getlist("channel_ids"):
        try:
            channel_ids.append(str(int(raw)))
        except (TypeError, ValueError):
            continue
    return {
        "title": str(form.get("title") or "").strip(),
        "name": str(form.get("name") or "").strip(),
        "enabled": form.get("enabled") in ("1", "on", "true"),
        "cron_expr": str(form.get("cron_expr") or "").strip(),
        "scope_type": str(form.get("scope_type") or "today"),
        "day_start_hour": str(form.get("day_start_hour") or "4").strip(),
        "scope_hours": str(form.get("scope_hours") or "24").strip(),
        "condition_logic": str(form.get("condition_logic") or "all"),
        "notify_when": str(form.get("notify_when") or "matched"),
        "conditions": conditions,
        "channel_ids": channel_ids,
    }


def _parse_and_validate_task(form, existing: dict | None, titles: list[dict], channels: list[dict]):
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

    valid_channel_ids = {int(c["id"]) for c in channels}
    channel_ids: list[int] = []
    for raw in values["channel_ids"]:
        try:
            cid = int(raw)
        except ValueError:
            continue
        if cid in valid_channel_ids and cid not in channel_ids:
            channel_ids.append(cid)
    if not channel_ids:
        errors.append("请至少选择一个启用的通知渠道；还没有渠道时请先到「通知渠道」创建。")

    data = {
        "title": title,
        "name": values["name"],
        "enabled": values["enabled"],
        "cron_expr": "\n".join(split_cron_lines(values["cron_expr"])),
        "scope_type": scope_type,
        "day_start_hour": day_start_hour if day_start_hour >= 0 else 4,
        "scope_hours": scope_hours if scope_hours >= 1 else 24,
        "condition_logic": logic,
        "conditions": conditions,
        "notify_when": notify_when,
        "channel_ids": channel_ids,
    }
    return data, errors


def _render_task_form(
    request: Request,
    session: dict,
    *,
    mode: str,
    row: dict | None,
    values: dict,
    titles: list[dict],
    channels: list[dict],
    errors: list[str] | None = None,
    status_code: int = 200,
):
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
        "channels": channels,
        "condition_types": CONDITION_TYPES,
        "scope_types": SCOPE_TYPES,
        "notify_when_options": NOTIFY_WHEN,
        "form_action": "/admin/tasks/new" if mode == "new" else f"/admin/tasks/{row['id']}/edit",
        "smtp_ready": bool(
            request.app.state.settings.smtp_host
            and request.app.state.settings.smtp_user
            and request.app.state.settings.smtp_password
        ),
    }
    return templates.TemplateResponse(request, "task_form.html", context, status_code=status_code)


def _enrich_task(task: dict, title_map: dict, channel_map: dict) -> dict:
    item = dict(task)
    session = title_map.get(task.get("title") or "") or {}
    item["session_name"] = session.get("display_name") or task.get("title") or ""
    item["cron_lines"] = split_cron_lines(task.get("cron_expr"))
    item["condition_summary"] = describe_conditions(task)
    item["scope_summary"] = describe_scope(task)
    channels = [channel_map.get(cid) for cid in (task.get("channel_ids") or [])]
    item["channel_names"] = [c.get("name") if c else f"渠道#{cid}" for c, cid in zip(channels, task.get("channel_ids") or [])]
    item["last_status_label"] = TASK_STATUS_LABELS.get(task.get("last_status") or "", task.get("last_status") or "尚未运行")
    item["last_run_at"] = task.get("last_run_at")
    return item


@router.get("/admin/tasks", response_class=HTMLResponse)
async def tasks_page(request: Request, source: str = "", notice: str = "", result: str = "", detail: str = ""):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    store = request.app.state.store
    source = (source or "").strip()
    titles: list[dict] = []
    channels: list[dict] = []
    tasks: list[dict] = []
    error_text = None
    try:
        titles = store.list_titles()
        channels = store.list_channels()
        tasks = store.list_tasks()
    except Exception as exc:  # noqa: BLE001
        log.error("读取定时任务失败: %s", exc)
        error_text = "数据库暂时不可用，请稍后重试。"
    if source:
        tasks = [t for t in tasks if t.get("title") == source]
    title_map = {t["title"]: t for t in titles}
    channel_map = {c["id"]: c for c in channels}
    rows = [_enrich_task(t, title_map, channel_map) for t in tasks]

    notice_text = NOTICES.get(notice)
    if notice == "ran":
        label = TASK_STATUS_LABELS.get(result or "", result or "已运行")
        notice_text = f"任务已运行：{label}。{detail or ''}".strip()
    if notice == "task_ran_error":
        error_text = f"任务运行失败：{detail}" if detail else "任务运行失败。"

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
            "channels": channels,
            "source": source,
            "total_tasks": len(rows),
        },
    )


@router.get("/admin/tasks/new", response_class=HTMLResponse)
async def task_new_page(request: Request, title: str = ""):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    store = request.app.state.store
    try:
        titles = store.list_titles()
        channels = store.list_channels()
    except Exception as exc:  # noqa: BLE001
        log.error("读取任务表单数据失败: %s", exc)
        titles, channels = [], []
    values = _task_values()
    if title and any(t.get("title") == title for t in titles):
        values["title"] = title
    return _render_task_form(request, session, mode="new", row=None, values=values, titles=titles, channels=channels)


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
        channels = store.list_channels()
    except Exception as exc:  # noqa: BLE001
        log.error("读取任务表单数据失败: %s", exc)
        titles, channels = [], []
    data, errors = _parse_and_validate_task(form, None, titles, channels)
    values = _submitted_task_values(form)
    if errors:
        return _render_task_form(
            request, session, mode="new", row=None, values=values,
            titles=titles, channels=channels, errors=errors, status_code=400,
        )
    try:
        store.create_task(data)
    except Exception as exc:  # noqa: BLE001
        log.error("创建定时任务失败: %s", exc)
        return _render_task_form(
            request, session, mode="new", row=None, values=values,
            titles=titles, channels=channels,
            errors=["保存失败：数据库暂时不可用，请稍后重试。"], status_code=503,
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
        channels = store.list_channels()
    except Exception as exc:  # noqa: BLE001
        log.error("读取定时任务 %s 失败: %s", task_id, exc)
        return RedirectResponse(url="/admin/tasks", status_code=303)
    if not row:
        return RedirectResponse(url="/admin/tasks", status_code=303)
    return _render_task_form(
        request, session, mode="edit", row=row, values=_task_values(row), titles=titles, channels=channels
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
        channels = store.list_channels()
    except Exception as exc:  # noqa: BLE001
        log.error("读取定时任务 %s 失败: %s", task_id, exc)
        return RedirectResponse(url="/admin/tasks", status_code=303)
    if not existing:
        return RedirectResponse(url="/admin/tasks", status_code=303)
    data, errors = _parse_and_validate_task(form, existing, titles, channels)
    values = _submitted_task_values(form)
    if errors:
        return _render_task_form(
            request, session, mode="edit", row=existing, values=values,
            titles=titles, channels=channels, errors=errors, status_code=400,
        )
    try:
        store.update_task(task_id, data)
    except Exception as exc:  # noqa: BLE001
        log.error("更新定时任务 %s 失败: %s", task_id, exc)
        return _render_task_form(
            request, session, mode="edit", row=existing, values=values,
            titles=titles, channels=channels,
            errors=["保存失败：数据库暂时不可用，请稍后重试。"], status_code=503,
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
    result = await asyncio.to_thread(run_task, store, settings, task)
    query = urlencode(
        {"notice": "ran", "result": result.get("status") or "", "detail": str(result.get("message") or "")[:300]}
    )
    return RedirectResponse(url=f"/admin/tasks?{query}", status_code=303)