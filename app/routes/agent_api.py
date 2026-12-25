"""Agent 操作 API：用临时 Key 配置会话、定时任务、通知渠道并查询消息。

所有接口前缀 /api/agent，鉴权使用 Authorization: Bearer whk_... 或 X-API-Key。
完整字段说明见 docs/agent-api.md；仓库根目录 AGENTS.md 为接入入口。
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..agent_auth import AGENT_SCOPES, agent_key_status, authenticate_agent
from ..security import generate_static_token
from ..task_engine import (
    CHANNEL_TYPES,
    CONDITION_TYPES,
    MAIL_GATEWAY_DEFAULT_BASE,
    NOTIFY_WHEN,
    SCOPE_TYPES,
    TASK_STATUS_LABELS,
    TASK_TRIGGER_LABELS,
    run_task,
    send_test_task_notification,
    split_cron_lines,
)
from ..timeutil import now_naive, now_tz
from .admin import _base_url, _enrich_title, _form_values, _parse_and_validate_title
from .api import _parse_dt
from .automation import (
    NOTIFIER_FORM_FIELDS,
    XXTUI_CHANNELS,
    XXTUI_DEFAULT_BASE,
    _enrich_task,
    _parse_and_validate_task,
    _schedule_preview,
)

log = logging.getLogger("webhook_hub.agent_api")

router = APIRouter(prefix="/api/agent", tags=["agent"])

MAX_JSON_BYTES = 512 * 1024

# ---------- 通用辅助 ----------
def _dt_text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)


def _err(status: int, message: str, **extra) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "error": message, **extra})


def _validation_error(errors: list[str]) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={"ok": False, "error": "；".join(errors), "errors": errors},
    )


async def _read_json(request: Request) -> tuple[dict | None, JSONResponse | None]:
    raw = await request.body()
    if len(raw) > MAX_JSON_BYTES:
        return None, _err(413, f"request body too large (max {MAX_JSON_BYTES} bytes)")
    if not raw.strip():
        return {}, None
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None, _err(400, "invalid JSON body")
    if not isinstance(data, dict):
        return None, _err(400, "JSON body must be an object")
    return data, None


def _unknown_fields(payload: dict, allowed: set[str]) -> JSONResponse | None:
    unknown = sorted(k for k in payload if k not in allowed)
    if unknown:
        return _err(
            400,
            "unknown field(s): " + ", ".join(unknown),
            unknown_fields=unknown,
            allowed_fields=sorted(allowed),
        )
    return None


def _bool_value(value, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off", ""):
            return False
    raise ValueError(f"field '{field}' must be a boolean")


def _bool_text(flag: bool) -> str:
    return "1" if flag else ""


def _list_text(value, field: str) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        if any(isinstance(x, (dict, list)) for x in value):
            raise ValueError(f"field '{field}' must be a list of strings")
        return ", ".join(str(x).strip() for x in value if str(x).strip())
    if isinstance(value, str):
        return value.strip()
    raise ValueError(f"field '{field}' must be a string or list of strings")


def _storage_unavailable(scope: str, exc: Exception) -> JSONResponse:
    log.error("Agent API %s 存储操作失败: %s", scope, exc)
    return _err(503, "storage unavailable")


# ---------- 会话（titles） ----------
SESSION_UPDATE_FIELDS = {
    "session",
    "title",
    "display_name",
    "enabled",
    "token_mode",
    "token",
    "rotate_token",
    "token_in_path",
    "token_in_header",
    "ip_policy",
    "ip_list",
    "retention_mode",
    "retention_days",
    "dynamic_rule",
    "display_fields",
    "image_fields",
    "signature_enabled",
    "signature_secret",
    "signature_window_seconds",
    "read_token_mode",
    "read_token",
    "rotate_read_token",
    "read_dynamic_rule",
}
SESSION_CREATE_FIELDS = set(SESSION_UPDATE_FIELDS)
DYNAMIC_RULE_KEYS = {"clear_text", "date_tz", "date_format", "algorithm", "token_length", "window"}


def _apply_dynamic_rule(fv: dict, raw, prefix: str, field: str) -> None:
    if raw is None:
        return
    if not isinstance(raw, dict):
        raise ValueError(f"field '{field}' must be an object")
    unknown = sorted(k for k in raw if k not in DYNAMIC_RULE_KEYS)
    if unknown:
        raise ValueError(f"unknown {field} field(s): " + ", ".join(unknown))
    mapping = {
        "clear_text": f"{prefix}clear_text",
        "date_tz": f"{prefix}date_tz",
        "date_format": f"{prefix}date_format",
        "algorithm": f"{prefix}algorithm",
        "token_length": f"{prefix}token_length",
        "window": f"{prefix}window",
    }
    for key, form_key in mapping.items():
        if key in raw and raw[key] is not None:
            fv[form_key] = str(raw[key])


def _session_parse_form(existing: dict | None, payload: dict) -> dict:
    fv = _form_values(existing)
    for key in ("enabled", "token_in_path", "token_in_header", "signature_enabled"):
        fv[key] = _bool_text(bool(fv.get(key)))

    if "session" in payload or "title" in payload:
        raw = payload["session"] if "session" in payload else payload["title"]
        fv["title"] = "" if raw is None else str(raw).strip()
    if "display_name" in payload:
        fv["display_name"] = "" if payload["display_name"] is None else str(payload["display_name"]).strip()

    for bool_field in ("enabled", "token_in_path", "token_in_header", "signature_enabled"):
        if bool_field in payload:
            fv[bool_field] = _bool_text(_bool_value(payload[bool_field], bool_field))

    if "token_mode" in payload and payload["token_mode"] is not None:
        fv["token_mode"] = str(payload["token_mode"]).strip()
    if "rotate_token" in payload and _bool_value(payload["rotate_token"], "rotate_token"):
        if "token" in payload:
            raise ValueError("cannot use 'token' and 'rotate_token' together")
        # 直接填入新随机值，确保静态模式下不会走「留空保留旧 Token」分支
        fv["token"] = generate_static_token()
    if "token" in payload and payload["token"] is not None:
        raw_token = str(payload["token"]).strip()
        fv["token"] = "" if raw_token == "***" else raw_token

    if "ip_policy" in payload and payload["ip_policy"] is not None:
        fv["ip_policy"] = str(payload["ip_policy"]).strip()
    if "ip_list" in payload:
        raw_ip = payload["ip_list"]
        if raw_ip is None:
            fv["ip_list"] = ""
        elif isinstance(raw_ip, list):
            fv["ip_list"] = "\n".join(str(x).strip() for x in raw_ip if str(x).strip())
        else:
            fv["ip_list"] = str(raw_ip)

    if "retention_mode" in payload and payload["retention_mode"] is not None:
        fv["retention_mode"] = str(payload["retention_mode"]).strip()
    if "retention_days" in payload:
        value = payload["retention_days"]
        if value is None:
            fv["retention_mode"] = "global"
            fv["retention_days"] = ""
        else:
            try:
                days = int(value)
            except (TypeError, ValueError):
                days = -1
            if "retention_mode" not in payload:
                fv["retention_mode"] = "forever" if days == 0 else "custom"
            fv["retention_days"] = str(days)

    if "display_fields" in payload:
        fv["display_fields"] = _list_text(payload["display_fields"], "display_fields")
    if "image_fields" in payload:
        fv["image_fields"] = _list_text(payload["image_fields"], "image_fields")

    if "signature_secret" in payload:
        raw_secret = payload["signature_secret"]
        if raw_secret is None or str(raw_secret).strip() == "***":
            fv["signature_secret"] = ""
        else:
            fv["signature_secret"] = str(raw_secret).strip()
    if "signature_window_seconds" in payload and payload["signature_window_seconds"] is not None:
        fv["signature_window_seconds"] = str(payload["signature_window_seconds"]).strip()

    if "dynamic_rule" in payload:
        _apply_dynamic_rule(fv, payload["dynamic_rule"], "", "dynamic_rule")

    if "read_token_mode" in payload and payload["read_token_mode"] is not None:
        fv["read_token_mode"] = str(payload["read_token_mode"]).strip()
    if "rotate_read_token" in payload and _bool_value(payload["rotate_read_token"], "rotate_read_token"):
        if "read_token" in payload:
            raise ValueError("cannot use 'read_token' and 'rotate_read_token' together")
        fv["read_token"] = generate_static_token()
    if "read_token" in payload and payload["read_token"] is not None:
        raw_read = str(payload["read_token"]).strip()
        fv["read_token"] = "" if raw_read == "***" else raw_read
    if "read_dynamic_rule" in payload:
        _apply_dynamic_rule(fv, payload["read_dynamic_rule"], "read_", "read_dynamic_rule")
    return fv


def _receive_url(base_url: str, row: dict) -> str:
    path = f"/hook/{row['title']}"
    mode = row.get("token_mode") or "static"
    if mode == "static" and row.get("token_in_path") and row.get("token"):
        return f"{base_url}{path}/{row['token']}"
    return f"{base_url}{path}"


def _session_secret(row: dict, existing: dict | None, base_url: str) -> dict:
    """新建或 Token 发生变化时，返回一次明文 Token 与接收 URL。"""
    secret: dict = {}
    mode = row.get("token_mode") or "static"
    if mode == "static" and row.get("token"):
        changed = existing is None or (existing.get("token") or "") != (row.get("token") or "")
        if changed:
            secret["token"] = row.get("token")
            secret["receive_url"] = _receive_url(base_url, row)
            if row.get("token_in_header"):
                secret["token_header"] = "X-Webhook-Token"
    read_mode = row.get("read_token_mode") or "global"
    if read_mode == "static" and row.get("read_token"):
        changed = (
            existing is None
            or (existing.get("read_token_mode") or "global") != "static"
            or (existing.get("read_token") or "") != (row.get("read_token") or "")
        )
        if changed:
            secret["read_token"] = row.get("read_token")
            secret["read_api_url"] = f"{base_url}/api/messages?source={row['title']}"
    return secret


def _public_session(row: dict, request: Request) -> dict:
    settings = request.app.state.settings
    base_url = _base_url(request)
    now = now_tz()
    enriched = _enrich_title(row, base_url, now, settings.retention_days)
    mode = row.get("token_mode") or "static"
    read_mode = row.get("read_token_mode") or "global"
    item = {
        "id": row.get("id"),
        "session": row.get("title"),
        "display_name": row.get("display_name") or "",
        "enabled": bool(row.get("enabled", True)),
        "token_mode": mode,
        "token_in_path": bool(row.get("token_in_path", True)),
        "token_in_header": bool(row.get("token_in_header", False)),
        "ip_policy": row.get("ip_policy") or "none",
        "ip_list": row.get("ip_list") or "",
        "retention_days": row.get("retention_days"),
        "dynamic_rule": enriched.get("rule") if mode == "dynamic" else None,
        "display_fields": row.get("display_fields") or [],
        "image_fields": row.get("image_fields") or [],
        "signature_enabled": bool(row.get("signature_secret")),
        "signature_secret": "***" if row.get("signature_secret") else "",
        "signature_window_seconds": int(row.get("signature_window_seconds") or 300),
        "read_token_mode": read_mode,
        "read_dynamic_rule": enriched.get("read_rule") if read_mode == "dynamic" else None,
        "receive_url": enriched.get("path_url"),
        "plain_url": enriched.get("plain_url"),
        "token_masked": enriched.get("masked_token") if mode == "static" else "",
        "read_token_masked": enriched.get("read_masked_token") if read_mode == "static" else "",
        "created_at": _dt_text(row.get("created_at")),
        "updated_at": _dt_text(row.get("updated_at")),
    }
    if mode == "dynamic":
        item["current_token"] = enriched.get("current_token")
        item["token_deadline"] = enriched.get("deadline")
    if read_mode == "dynamic":
        item["read_current_token"] = enriched.get("read_current_token")
        item["read_token_deadline"] = enriched.get("read_deadline")
    return item


def _title_row(store, title: str) -> dict | None:
    return store.get_title(title)


@router.get("/me")
async def agent_me(request: Request):
    key_row, err = authenticate_agent(request)
    if err:
        return err
    status, remaining = agent_key_status(key_row)
    scopes = key_row.get("scopes") or []
    return {
        "ok": True,
        "key": {
            "id": key_row.get("id"),
            "name": key_row.get("name"),
            "key_prefix": f"whk_{key_row.get('key_prefix')}_…",
            "scopes": scopes,
            "scope_labels": {s: AGENT_SCOPES.get(s, s) for s in scopes},
            "status": status,
            "remaining_seconds": remaining,
            "expires_at": _dt_text(key_row.get("expires_at")),
            "created_at": _dt_text(key_row.get("created_at")),
            "created_by": key_row.get("created_by"),
            "last_used_at": _dt_text(key_row.get("last_used_at")),
        },
    }


@router.get("/meta")
async def agent_meta(request: Request):
    _key_row, err = authenticate_agent(request)
    if err:
        return err
    channels = {}
    for ctype, label in CHANNEL_TYPES.items():
        channels[ctype] = {
            "name": label,
            "secret_fields": NOTIFIER_SECRET_KEYS.get(ctype, []),
        }
    return {
        "ok": True,
        "api_prefix": "/api/agent",
        "server_time": _dt_text(now_tz()),
        "scopes": [{"scope": s, "label": label} for s, label in AGENT_SCOPES.items()],
        "channels": channels,
        "condition_types": CONDITION_TYPES,
        "scope_types": SCOPE_TYPES,
        "notify_when": NOTIFY_WHEN,
        "task_status_labels": TASK_STATUS_LABELS,
        "task_trigger_labels": TASK_TRIGGER_LABELS,
        "xxtui_channels": XXTUI_CHANNELS,
        "dynamic_rule_fields": sorted(DYNAMIC_RULE_KEYS),
        "docs": "docs/agent-api.md",
    }


@router.get("/sessions")
async def agent_list_sessions(request: Request):
    _key_row, err = authenticate_agent(request, "sessions:read")
    if err:
        return err
    store = request.app.state.store
    try:
        rows = store.list_titles()
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("list_sessions", exc)
    return {"ok": True, "count": len(rows), "sessions": [_public_session(r, request) for r in rows]}


@router.post("/sessions")
async def agent_create_session(request: Request):
    _key_row, err = authenticate_agent(request, "sessions:write")
    if err:
        return err
    payload, body_err = await _read_json(request)
    if body_err:
        return body_err
    unknown_err = _unknown_fields(payload, SESSION_CREATE_FIELDS)
    if unknown_err:
        return unknown_err
    if not payload.get("session") and not payload.get("title"):
        return _validation_error(["field 'session' is required"])
    try:
        form_values = _session_parse_form(None, payload)
    except ValueError as exc:
        return _validation_error([str(exc)])
    store = request.app.state.store
    try:
        titles = store.list_titles()
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("create_session", exc)
    data, errors = _parse_and_validate_title(form_values, None, titles)
    if errors:
        return _validation_error(errors)
    try:
        new_id = store.create_title(data)
        fresh = store.get_title(data["title"]) or {
            **data,
            "id": new_id,
            "created_at": now_naive(),
            "updated_at": now_naive(),
        }
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("create_session", exc)
    log.info("Agent API 创建会话 %s（key=%s）", data["title"], _key_row.get("name"))
    secret = _session_secret(fresh, None, _base_url(request))
    return JSONResponse(
        status_code=201,
        content={"ok": True, "session": _public_session(fresh, request), "secret": secret},
    )


@router.get("/sessions/{session}")
async def agent_get_session(request: Request, session: str):
    _key_row, err = authenticate_agent(request, "sessions:read")
    if err:
        return err
    store = request.app.state.store
    try:
        row = _title_row(store, session)
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("get_session", exc)
    if not row:
        return _err(404, "session not found")
    return {"ok": True, "session": _public_session(row, request)}


async def _update_session_from_payload(request: Request, existing: dict, payload: dict):
    try:
        form_values = _session_parse_form(existing, payload)
    except ValueError as exc:
        return _validation_error([str(exc)])
    store = request.app.state.store
    try:
        titles = store.list_titles()
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("update_session", exc)
    data, errors = _parse_and_validate_title(form_values, existing, titles)
    if errors:
        return _validation_error(errors)
    try:
        store.update_title(existing["id"], data)
        fresh = store.get_title(data["title"]) or {**existing, **data, "updated_at": now_naive()}
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("update_session", exc)
    secret = _session_secret(fresh, existing, _base_url(request))
    return {"ok": True, "session": _public_session(fresh, request), "secret": secret}


@router.patch("/sessions/{session}")
@router.put("/sessions/{session}")
async def agent_update_session(request: Request, session: str):
    _key_row, err = authenticate_agent(request, "sessions:write")
    if err:
        return err
    store = request.app.state.store
    try:
        existing = _title_row(store, session)
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("update_session", exc)
    if not existing:
        return _err(404, "session not found")
    payload, body_err = await _read_json(request)
    if body_err:
        return body_err
    unknown_err = _unknown_fields(payload, SESSION_UPDATE_FIELDS)
    if unknown_err:
        return unknown_err
    if "session" in payload or "title" in payload:
        return _err(
            400,
            "session identifier cannot be changed; create a new session instead",
            allowed_fields=sorted(SESSION_UPDATE_FIELDS - {"session", "title"}),
        )
    return await _update_session_from_payload(request, existing, payload)


@router.delete("/sessions/{session}")
async def agent_delete_session(request: Request, session: str):
    _key_row, err = authenticate_agent(request, "sessions:write")
    if err:
        return err
    store = request.app.state.store
    try:
        existing = _title_row(store, session)
        if not existing:
            return _err(404, "session not found")
        store.delete_title(existing["id"])
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("delete_session", exc)
    log.info("Agent API 删除会话 %s（key=%s）", session, _key_row.get("name"))
    return {"ok": True, "deleted": session}


@router.post("/sessions/{session}/rotate-token")
async def agent_rotate_session_token(request: Request, session: str):
    _key_row, err = authenticate_agent(request, "sessions:write")
    if err:
        return err
    payload, body_err = await _read_json(request)
    if body_err:
        return body_err
    unknown_err = _unknown_fields(payload, {"kind"})
    if unknown_err:
        return unknown_err
    kind = str(payload.get("kind") or "receive").strip().lower()
    if kind not in ("receive", "read"):
        return _validation_error(["field 'kind' must be 'receive' or 'read'"])
    store = request.app.state.store
    try:
        existing = _title_row(store, session)
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("rotate_token", exc)
    if not existing:
        return _err(404, "session not found")
    if kind == "receive" and (existing.get("token_mode") or "static") != "static":
        return _err(400, "rotate-token(kind=receive) only supports token_mode=static")
    if kind == "read" and (existing.get("read_token_mode") or "global") != "static":
        return _err(400, "rotate-token(kind=read) only supports read_token_mode=static")
    rotate_payload = {"rotate_token": True} if kind == "receive" else {"rotate_read_token": True}
    result = await _update_session_from_payload(request, existing, rotate_payload)
    if isinstance(result, JSONResponse):
        return result
    result["kind"] = kind
    log.info("Agent API 轮换会话 %s 的 %s token（key=%s）", session, kind, _key_row.get("name"))
    return result


# ---------- 通知渠道字段映射 ----------
NOTIFIER_SECRET_KEYS: dict[str, list[str]] = {
    "email": ["smtp_password"],
    "mail_gateway": ["api_key"],
    "pushplus": ["token"],
    "xxtui": ["token"],
    "feishu": ["webhook_url", "secret"],
    "wecom": ["webhook_url"],
    "dingtalk": ["webhook_url", "secret"],
    "bark": ["key"],
    "serverchan": ["sendkey"],
    "gotify": ["token"],
    "ntfy": ["token"],
    "telegram": ["bot_token"],
    "discord": ["webhook_url"],
    "onebot": ["token"],
}

# (config key, 表单字段名, 类型) 类型：normal / secret / headers / dict
NOTIFIER_FIELD_MAP: dict[str, list[tuple[str, str, str]]] = {
    "webhook": [
        ("url", "notify_webhook_url", "normal"),
        ("method", "notify_webhook_method", "normal"),
        ("headers", "notify_webhook_headers", "headers"),
        ("body_template", "notify_webhook_body_template", "normal"),
        ("content_type", "notify_webhook_content_type", "normal"),
    ],
    "websocket": [
        ("url", "notify_ws_url", "normal"),
        ("headers", "notify_ws_headers", "headers"),
    ],
    "email": [
        ("to", "notify_email_to", "normal"),
        ("subject_prefix", "notify_email_subject_prefix", "normal"),
        ("smtp_host", "notify_email_smtp_host", "normal"),
        ("smtp_port", "notify_email_smtp_port", "normal"),
        ("smtp_user", "notify_email_smtp_user", "normal"),
        ("smtp_password", "notify_email_smtp_pass", "secret"),
        ("smtp_from_name", "notify_email_smtp_from_name", "normal"),
    ],
    "mail_gateway": [
        ("api_base", "notify_mg_api_base", "normal"),
        ("api_key", "notify_mg_api_key", "secret"),
        ("to", "notify_mg_to", "normal"),
        ("subject_prefix", "notify_mg_subject_prefix", "normal"),
        ("from", "notify_mg_from", "normal"),
    ],
    "pushplus": [
        ("token", "notify_pp_token", "secret"),
        ("topic", "notify_pp_topic", "normal"),
        ("template", "notify_pp_template", "normal"),
    ],
    "xxtui": [
        ("token", "notify_xt_token", "secret"),
        ("api_base", "notify_xt_api_base", "normal"),
        ("channel", "notify_xt_channel", "normal"),
    ],
    "feishu": [
        ("webhook_url", "notify_feishu_url", "secret"),
        ("secret", "notify_feishu_secret", "secret"),
    ],
    "wecom": [("webhook_url", "notify_wecom_url", "secret")],
    "dingtalk": [
        ("webhook_url", "notify_dingtalk_url", "secret"),
        ("secret", "notify_dingtalk_secret", "secret"),
    ],
    "bark": [
        ("server", "notify_bark_server", "normal"),
        ("key", "notify_bark_key", "secret"),
        ("group", "notify_bark_group", "normal"),
    ],
    "serverchan": [
        ("sendkey", "notify_sc_key", "secret"),
        ("api_base", "notify_sc_api_base", "normal"),
    ],
    "gotify": [
        ("server", "notify_gotify_server", "normal"),
        ("token", "notify_gotify_token", "secret"),
        ("priority", "notify_gotify_priority", "normal"),
    ],
    "ntfy": [
        ("server", "notify_ntfy_server", "normal"),
        ("topic", "notify_ntfy_topic", "normal"),
        ("token", "notify_ntfy_token", "secret"),
        ("priority", "notify_ntfy_priority", "normal"),
    ],
    "telegram": [
        ("bot_token", "notify_tg_token", "secret"),
        ("chat_id", "notify_tg_chat_id", "normal"),
        ("api_base", "notify_tg_api_base", "normal"),
    ],
    "discord": [("webhook_url", "notify_discord_url", "secret")],
    "onebot": [
        ("api_base", "notify_onebot_api_base", "normal"),
        ("token", "notify_onebot_token", "secret"),
        ("user_id", "notify_onebot_user_id", "normal"),
        ("group_id", "notify_onebot_group_id", "normal"),
    ],
}


def _mask_notifier_config(ctype: str, cfg: dict | None) -> dict:
    secret_keys = set(NOTIFIER_SECRET_KEYS.get(ctype, []))
    out: dict = {}
    for key, value in (cfg or {}).items():
        if key in secret_keys and value not in (None, ""):
            out[key] = "***"
        else:
            out[key] = value
    return out


def _apply_notifier_to_form(ctype: str, cfg: dict, values: dict) -> None:
    for cfg_key, field, kind in NOTIFIER_FIELD_MAP.get(ctype, []):
        if cfg_key not in cfg or cfg[cfg_key] is None:
            continue
        value = cfg[cfg_key]
        if kind == "headers":
            if isinstance(value, dict):
                value = "\n".join(f"{k}: {v}" for k, v in value.items())
            elif isinstance(value, list):
                value = "\n".join(str(x) for x in value)
        elif isinstance(value, bool):
            value = "1" if value else "0"
        elif isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        values[field] = str(value)


def _existing_task_values(row: dict | None) -> tuple[dict, dict[str, dict], list[dict]]:
    """把已有任务转为表单字段、通知渠道配置字典（含明文，服务端内部使用）和条件列表。"""
    values = {field: "" for field in NOTIFIER_FORM_FIELDS}
    values["notify_webhook_method"] = "POST"
    values["notify_webhook_content_type"] = "application/json"
    values["notify_email_smtp_port"] = "465"
    values["notify_email_smtp_from_name"] = "Webhook Hub"
    values["notify_mg_api_base"] = MAIL_GATEWAY_DEFAULT_BASE
    values["notify_pp_template"] = "txt"
    values["notify_xt_api_base"] = XXTUI_DEFAULT_BASE
    values["notify_bark_server"] = "https://api.day.app"
    values["notify_sc_api_base"] = "https://sctapi.ftqq.com"
    values["notify_gotify_priority"] = "5"
    values["notify_ntfy_server"] = "https://ntfy.sh"
    values["notify_ntfy_priority"] = "3"
    values["notify_tg_api_base"] = "https://api.telegram.org"
    values["notify_onebot_api_base"] = "http://127.0.0.1:3000"

    conditions: list[dict] = []
    notifier_cfgs: dict[str, dict] = {}
    if row:
        values.update(
            {
                "title": row.get("title") or "",
                "name": row.get("name") or "",
                "enabled": _bool_text(bool(row.get("enabled", True))),
                "cron_expr": row.get("cron_expr") or "",
                "scope_type": row.get("scope_type") or "today",
                "day_start_hour": str(row.get("day_start_hour") if row.get("day_start_hour") is not None else 4),
                "scope_hours": str(row.get("scope_hours") or 24),
                "scope_minutes": str(row.get("scope_minutes") or 10),
                "condition_logic": row.get("condition_logic") or "all",
                "notify_when": row.get("notify_when") or "matched",
            }
        )
        conditions = [
            {"type": c.get("type") or "keyword", "path": c.get("path") or "", "value": c.get("value") or ""}
            for c in (row.get("conditions") or [])
            if isinstance(c, dict)
        ]
        for notifier in row.get("notifiers") or []:
            if not isinstance(notifier, dict):
                continue
            ctype = notifier.get("type")
            if ctype in CHANNEL_TYPES:
                cfg = dict(notifier.get("config") or {})
                notifier_cfgs[ctype] = cfg
                _apply_notifier_to_form(ctype, cfg, values)
    return values, notifier_cfgs, conditions


TASK_FIELDS = {
    "session",
    "title",
    "name",
    "enabled",
    "cron",
    "cron_expr",
    "scope_type",
    "day_start_hour",
    "scope_hours",
    "scope_minutes",
    "condition_logic",
    "conditions",
    "notify_when",
    "notifiers",
}
TASK_UPDATE_FIELDS = set(TASK_FIELDS)


class _FormShim:
    """给 automation._parse_and_validate_task 提供表单接口。"""

    def __init__(self, values: dict, lists: dict[str, list[str]]):
        self._values = values
        self._lists = lists

    def get(self, key: str, default=None):
        return self._values.get(key, default)

    def getlist(self, key: str) -> list[str]:
        return list(self._lists.get(key, []))


def _task_parse_form(
    existing: dict | None,
    payload: dict,
    *,
    creating: bool,
) -> tuple[dict, dict[str, list[str]], list[str]]:
    errors: list[str] = []
    values, notifier_cfgs, conditions = _existing_task_values(existing)
    notifier_types = [t for t in CHANNEL_TYPES if t in notifier_cfgs]

    if "session" in payload or "title" in payload:
        raw = payload["session"] if "session" in payload else payload["title"]
        values["title"] = "" if raw is None else str(raw).strip()
    if "name" in payload:
        values["name"] = "" if payload["name"] is None else str(payload["name"]).strip()
    if "enabled" in payload:
        values["enabled"] = _bool_text(_bool_value(payload["enabled"], "enabled"))

    if "cron" in payload or "cron_expr" in payload:
        raw_cron = payload["cron"] if "cron" in payload else payload["cron_expr"]
        if isinstance(raw_cron, list):
            values["cron_expr"] = "\n".join(str(x).strip() for x in raw_cron if str(x).strip())
        elif raw_cron is None:
            values["cron_expr"] = ""
        else:
            values["cron_expr"] = str(raw_cron)

    for field, default in (
        ("scope_type", "today"),
        ("day_start_hour", "4"),
        ("scope_hours", "24"),
        ("scope_minutes", "10"),
        ("condition_logic", "all"),
        ("notify_when", "matched"),
    ):
        if field in payload:
            values[field] = default if payload[field] is None else str(payload[field]).strip()

    if "conditions" in payload:
        raw_conditions = payload["conditions"]
        if raw_conditions is None:
            raw_conditions = []
        if not isinstance(raw_conditions, list):
            raise ValueError("field 'conditions' must be a list of objects")
        if len(raw_conditions) > 50:
            raise ValueError("too many conditions (max 50)")
        conditions = []
        for idx, cond in enumerate(raw_conditions, start=1):
            if not isinstance(cond, dict):
                raise ValueError(f"conditions[{idx}] must be an object")
            unknown = sorted(k for k in cond if k not in {"type", "path", "value"})
            if unknown:
                raise ValueError(f"conditions[{idx}] unknown field(s): " + ", ".join(unknown))
            conditions.append(
                {
                    "type": str(cond.get("type") or "keyword"),
                    "path": "" if cond.get("path") is None else str(cond.get("path")),
                    "value": "" if cond.get("value") is None else str(cond.get("value")),
                }
            )

    if "notifiers" in payload:
        raw_notifiers = payload["notifiers"]
        if raw_notifiers is None:
            raw_notifiers = []
        if not isinstance(raw_notifiers, list):
            raise ValueError("field 'notifiers' must be a list of objects")
        if len(raw_notifiers) > len(CHANNEL_TYPES):
            raise ValueError("too many notifiers")
        new_cfgs: dict[str, dict] = {}
        order: list[str] = []
        for idx, item in enumerate(raw_notifiers, start=1):
            if not isinstance(item, dict):
                raise ValueError(f"notifiers[{idx}] must be an object")
            unknown = sorted(k for k in item if k not in {"type", "config"})
            if unknown:
                raise ValueError(f"notifiers[{idx}] unknown field(s): " + ", ".join(unknown))
            ctype = str(item.get("type") or "").strip()
            if ctype not in CHANNEL_TYPES:
                raise ValueError(f"notifiers[{idx}] unsupported type '{ctype}'")
            if ctype in new_cfgs:
                raise ValueError(f"duplicate notifier type '{ctype}'")
            raw_cfg = item.get("config")
            if raw_cfg is None:
                raw_cfg = {}
            if not isinstance(raw_cfg, dict):
                raise ValueError(f"notifiers[{idx}].config must be an object")
            old_cfg = notifier_cfgs.get(ctype) or {}
            merged = dict(old_cfg)
            secret_keys = set(NOTIFIER_SECRET_KEYS.get(ctype, []))
            allowed_keys = {k for k, _, _ in NOTIFIER_FIELD_MAP.get(ctype, [])}
            unknown_cfg = sorted(k for k in raw_cfg if k not in allowed_keys)
            if unknown_cfg:
                raise ValueError(f"notifiers[{idx}] ({ctype}) unknown config field(s): " + ", ".join(unknown_cfg))
            for key, value in raw_cfg.items():
                if key in secret_keys and (value is None or value == "" or value == "***"):
                    # 空字符串或 "***" 表示沿用已有密钥；新建渠道时留空交由校验报错
                    if key in old_cfg:
                        merged[key] = old_cfg[key]
                    else:
                        merged[key] = ""
                else:
                    merged[key] = value
            new_cfgs[ctype] = merged
            order.append(ctype)
        # 清空所有通知字段，再按合并结果回填，避免已移除渠道的旧值残留
        for field in NOTIFIER_FORM_FIELDS:
            values[field] = ""
        values.update(
            {
                "notify_webhook_method": "POST",
                "notify_webhook_content_type": "application/json",
                "notify_email_smtp_port": "465",
                "notify_email_smtp_from_name": "Webhook Hub",
                "notify_mg_api_base": MAIL_GATEWAY_DEFAULT_BASE,
                "notify_pp_template": "txt",
                "notify_xt_api_base": XXTUI_DEFAULT_BASE,
                "notify_bark_server": "https://api.day.app",
                "notify_sc_api_base": "https://sctapi.ftqq.com",
                "notify_gotify_priority": "5",
                "notify_ntfy_server": "https://ntfy.sh",
                "notify_ntfy_priority": "3",
                "notify_tg_api_base": "https://api.telegram.org",
                "notify_onebot_api_base": "http://127.0.0.1:3000",
            }
        )
        for ctype in order:
            _apply_notifier_to_form(ctype, new_cfgs[ctype], values)
        notifier_types = order

    if creating:
        if not values["title"]:
            errors.append("field 'session' is required")
        if not values["name"]:
            errors.append("field 'name' is required")
        if not values["cron_expr"]:
            errors.append("field 'cron' is required")

    cond_lists = {
        "cond_type": [c["type"] for c in conditions],
        "cond_path": [c["path"] for c in conditions],
        "cond_value": [c["value"] for c in conditions],
    }
    lists = {**cond_lists, "notify_types": list(notifier_types)}
    return values, lists, errors


def _public_schedule(cron_expr: str | None, enabled: bool = True) -> dict:
    schedule = _schedule_preview(cron_expr, enabled=enabled)
    return {
        "details": [
            {
                "cron": d.get("expr"),
                "description": d.get("text"),
                "next_run_at": _dt_text(d.get("next_run_at")),
                "next_run_relative": d.get("next_run_relative") or "",
            }
            for d in schedule.get("details") or []
        ],
        "next_run_at": _dt_text(schedule.get("next_run_at")),
        "next_run_relative": schedule.get("next_run_relative") or "",
        "next_runs": [_dt_text(x) for x in schedule.get("next_runs") or []],
        "interval_text": schedule.get("interval_text") or "",
    }


def _public_task(task: dict) -> dict:
    notifiers = []
    for item in task.get("notifiers") or []:
        if not isinstance(item, dict):
            continue
        ctype = item.get("type") or ""
        notifiers.append(
            {
                "type": ctype,
                "name": CHANNEL_TYPES.get(ctype, ctype),
                "config": _mask_notifier_config(ctype, item.get("config") or {}),
            }
        )
    enriched = _enrich_task(task, {})
    status = task.get("last_status") or ""
    return {
        "id": task.get("id"),
        "session": task.get("title"),
        "name": task.get("name"),
        "enabled": bool(task.get("enabled", True)),
        "cron": task.get("cron_expr") or "",
        "cron_lines": split_cron_lines(task.get("cron_expr")),
        "scope_type": task.get("scope_type") or "today",
        "day_start_hour": task.get("day_start_hour"),
        "scope_hours": task.get("scope_hours"),
        "scope_minutes": task.get("scope_minutes"),
        "condition_logic": task.get("condition_logic") or "all",
        "conditions": task.get("conditions") or [],
        "notify_when": task.get("notify_when") or "matched",
        "notifiers": notifiers,
        "notifier_summary": enriched.get("notifier_summary") or "",
        "last_run_at": _dt_text(task.get("last_run_at")),
        "last_status": status,
        "last_status_label": TASK_STATUS_LABELS.get(status, status or "尚未运行"),
        "last_message": task.get("last_message") or "",
        "created_at": _dt_text(task.get("created_at")),
        "updated_at": _dt_text(task.get("updated_at")),
        "schedule": _public_schedule(task.get("cron_expr"), bool(task.get("enabled", True))),
    }


@router.get("/tasks")
async def agent_list_tasks(request: Request, session: str = ""):
    _key_row, err = authenticate_agent(request, "tasks:read")
    if err:
        return err
    store = request.app.state.store
    try:
        tasks = store.list_tasks(title=session.strip() or None)
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("list_tasks", exc)
    items = [_public_task(t) for t in tasks]
    return {"ok": True, "count": len(items), "tasks": items}


@router.post("/tasks")
async def agent_create_task(request: Request):
    _key_row, err = authenticate_agent(request, "tasks:write")
    if err:
        return err
    payload, body_err = await _read_json(request)
    if body_err:
        return body_err
    unknown_err = _unknown_fields(payload, TASK_FIELDS)
    if unknown_err:
        return unknown_err
    try:
        values, lists, pre_errors = _task_parse_form(None, payload, creating=True)
    except ValueError as exc:
        return _validation_error([str(exc)])
    store = request.app.state.store
    try:
        titles = store.list_titles()
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("create_task", exc)
    data, errors = _parse_and_validate_task(_FormShim(values, lists), None, titles)
    all_errors = pre_errors + errors
    if all_errors:
        return _validation_error(all_errors)
    try:
        task_id = store.create_task(data)
        fresh = store.get_task(task_id) or {
            **data,
            "id": task_id,
            "created_at": now_naive(),
            "updated_at": now_naive(),
        }
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("create_task", exc)
    log.info("Agent API 创建任务 #%s %s（key=%s）", task_id, data.get("name"), _key_row.get("name"))
    return JSONResponse(status_code=201, content={"ok": True, "task": _public_task(fresh)})


@router.get("/tasks/{task_id}")
async def agent_get_task(request: Request, task_id: int):
    _key_row, err = authenticate_agent(request, "tasks:read")
    if err:
        return err
    try:
        task = request.app.state.store.get_task(task_id)
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("get_task", exc)
    if not task:
        return _err(404, "task not found")
    return {"ok": True, "task": _public_task(task)}


@router.patch("/tasks/{task_id}")
@router.put("/tasks/{task_id}")
async def agent_update_task(request: Request, task_id: int):
    _key_row, err = authenticate_agent(request, "tasks:write")
    if err:
        return err
    store = request.app.state.store
    try:
        existing = store.get_task(task_id)
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("update_task", exc)
    if not existing:
        return _err(404, "task not found")
    payload, body_err = await _read_json(request)
    if body_err:
        return body_err
    unknown_err = _unknown_fields(payload, TASK_UPDATE_FIELDS)
    if unknown_err:
        return unknown_err
    try:
        values, lists, pre_errors = _task_parse_form(existing, payload, creating=False)
    except ValueError as exc:
        return _validation_error([str(exc)])
    try:
        titles = store.list_titles()
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("update_task", exc)
    data, errors = _parse_and_validate_task(_FormShim(values, lists), existing, titles)
    all_errors = pre_errors + errors
    if all_errors:
        return _validation_error(all_errors)
    try:
        store.update_task(task_id, data)
        # update_task 不修改最近运行字段；重新读取保留状态
        fresh = store.get_task(task_id) or {**existing, **data, "updated_at": now_naive()}
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("update_task", exc)
    return {"ok": True, "task": _public_task(fresh)}


@router.delete("/tasks/{task_id}")
async def agent_delete_task(request: Request, task_id: int):
    _key_row, err = authenticate_agent(request, "tasks:write")
    if err:
        return err
    store = request.app.state.store
    try:
        existing = store.get_task(task_id)
        if not existing:
            return _err(404, "task not found")
        store.delete_task(task_id)
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("delete_task", exc)
    log.info("Agent API 删除任务 #%s（key=%s）", task_id, _key_row.get("name"))
    return {"ok": True, "deleted": task_id}


@router.get("/tasks/{task_id}/logs")
async def agent_task_logs(
    request: Request,
    task_id: int,
    status: str = "",
    page: int = 1,
    per_page: int = 20,
):
    _key_row, err = authenticate_agent(request, "tasks:read")
    if err:
        return err
    store = request.app.state.store
    try:
        task = store.get_task(task_id)
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("task_logs", exc)
    if not task:
        return _err(404, "task not found")
    page = max(1, page)
    per_page = max(1, min(100, per_page))
    status_clean = status.strip() or None
    try:
        rows, total = store.list_task_run_logs(task_id, status=status_clean, page=page, per_page=per_page)
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("task_logs", exc)
    pages = (total + per_page - 1) // per_page if total else 0
    logs = []
    for row in rows:
        item = dict(row)
        item["ran_at"] = _dt_text(item.get("ran_at"))
        item["trigger"] = item.get("trigger") or "schedule"
        item["trigger_label"] = TASK_TRIGGER_LABELS.get(item["trigger"], item["trigger"])
        item["status_label"] = TASK_STATUS_LABELS.get(item.get("status") or "", item.get("status") or "")
        logs.append(item)
    return {
        "ok": True,
        "task_id": task_id,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "total": total,
        "logs": logs,
    }


@router.post("/tasks/{task_id}/test-notify")
async def agent_test_notify(request: Request, task_id: int):
    _key_row, err = authenticate_agent(request, "tasks:run")
    if err:
        return err
    settings = request.app.state.settings
    store = request.app.state.store
    try:
        task = store.get_task(task_id)
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("test_notify", exc)
    if not task:
        return _err(404, "task not found")
    try:
        ok_count, failures = await asyncio.to_thread(send_test_task_notification, settings, task)
    except Exception as exc:  # noqa: BLE001
        log.warning("Agent API 测试通知失败 task=%s: %s", task_id, exc)
        return JSONResponse(
            status_code=502,
            content={"ok": False, "error": str(exc), "sent": 0, "failures": [str(exc)]},
        )
    return {
        "ok": True,
        "task_id": task_id,
        "sent": ok_count,
        "failures": failures,
        "all_ok": not failures,
    }


@router.post("/tasks/{task_id}/run")
async def agent_run_task(request: Request, task_id: int):
    _key_row, err = authenticate_agent(request, "tasks:run")
    if err:
        return err
    settings = request.app.state.settings
    store = request.app.state.store
    try:
        task = store.get_task(task_id)
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("run_task", exc)
    if not task:
        return _err(404, "task not found")
    try:
        result = await asyncio.to_thread(lambda: run_task(store, settings, task, manual=True))
    except Exception as exc:  # noqa: BLE001
        log.exception("Agent API 立即运行任务 #%s 异常", task_id)
        return _err(502, f"run failed: {exc}")
    log.info("Agent API 立即运行任务 #%s -> %s（key=%s）", task_id, result.get("status"), _key_row.get("name"))
    return {"ok": True, "task_id": task_id, "result": result}


# ---------- 消息只读查询 ----------
@router.get("/messages")
async def agent_messages(
    request: Request,
    source: str = "",
    since: str = "",
    until: str = "",
    keyword: str = "",
    limit: int = 100,
):
    _key_row, err = authenticate_agent(request, "messages:read")
    if err:
        return err
    since_dt = _parse_dt(since)
    until_dt = _parse_dt(until)
    if since and since_dt is None:
        return _err(400, "invalid since (use ISO time, e.g. 2026-12-18T04:00:00)")
    if until and until_dt is None:
        return _err(400, "invalid until (use ISO time, e.g. 2026-12-18T04:00:00)")
    limit = max(1, min(500, int(limit or 100)))
    store = request.app.state.store
    try:
        rows = store.list_messages_full(
            source=source.strip() or None,
            since=since_dt,
            until=until_dt,
            keyword=keyword.strip() or None,
            limit=limit,
        )
    except Exception as exc:  # noqa: BLE001
        return _storage_unavailable("messages", exc)
    items = []
    for row in rows:
        item = dict(row)
        item["received_at"] = _dt_text(item.get("received_at"))
        items.append(item)
    return {"ok": True, "count": len(items), "messages": items}