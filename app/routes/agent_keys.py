"""管理后台：Agent 临时接入密钥（生成 / 查看 / 吊销）。"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..agent_auth import (
    AGENT_SCOPES,
    DEFAULT_AGENT_SCOPES,
    DEFAULT_TTL_MINUTES,
    MAX_TTL_MINUTES,
    MIN_TTL_MINUTES,
    agent_key_status,
    generate_agent_api_key,
    normalize_scopes,
)
from ..timeutil import now_naive
from ..web import templates
from .admin import _forbidden_page, _login_redirect, _session

log = logging.getLogger("webhook_hub.agent_keys")

router = APIRouter()

STATUS_LABELS = {"active": "有效", "expired": "已过期", "revoked": "已吊销"}


def _fmt_dt(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)


def _key_rows(store, now: datetime | None = None) -> list[dict]:
    current = now or now_naive()
    rows: list[dict] = []
    for row in store.list_agent_api_keys():
        status, remaining = agent_key_status(row, current)
        scopes = normalize_scopes(row.get("scopes") or [])
        rows.append(
            {
                **row,
                "status": status,
                "status_label": STATUS_LABELS.get(status, status),
                "remaining_minutes": (remaining + 59) // 60 if remaining else 0,
                "scopes": scopes,
                "scopes_text": "、".join(AGENT_SCOPES.get(s, s) for s in scopes) or "无权限",
                "display_prefix": f"whk_{row.get('key_prefix')}_…",
                "expires_text": _fmt_dt(row.get("expires_at")),
                "created_text": _fmt_dt(row.get("created_at")),
                "last_used_text": _fmt_dt(row.get("last_used_at")),
                "revoked_text": _fmt_dt(row.get("revoked_at")),
            }
        )
    return rows


def _render_keys(
    request: Request,
    session: dict,
    *,
    new_key: str | None = None,
    new_key_name: str = "",
    error: str | None = None,
    notice: str | None = None,
    status_code: int = 200,
    form_name: str = "",
    form_ttl: int = DEFAULT_TTL_MINUTES,
    selected_scopes: list[str] | None = None,
):
    store = request.app.state.store
    return templates.TemplateResponse(
        request,
        "agent_keys.html",
        {
            "active": "agent-keys",
            "session": session,
            "key_rows": _key_rows(store),
            "scope_options": [(scope, label) for scope, label in AGENT_SCOPES.items()],
            "default_scopes": DEFAULT_AGENT_SCOPES,
            "selected_scopes": selected_scopes if selected_scopes is not None else DEFAULT_AGENT_SCOPES,
            "new_key": new_key,
            "new_key_name": new_key_name,
            "form_name": form_name,
            "form_ttl": form_ttl,
            "min_ttl": MIN_TTL_MINUTES,
            "max_ttl": MAX_TTL_MINUTES,
            "error": error,
            "notice": notice,
        },
        status_code=status_code,
    )


@router.get("/admin/agent-keys", response_class=HTMLResponse)
async def agent_keys_page(request: Request, revoked: str = ""):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    notice = "已吊销该临时 Key，使用它的 Agent 将立即无法访问 API。" if revoked == "1" else None
    error = "未找到对应的临时 Key。" if revoked == "missing" else None
    return _render_keys(request, session, notice=notice, error=error)


@router.post("/admin/agent-keys", response_class=HTMLResponse)
async def agent_keys_create(
    request: Request,
    name: str = Form(""),
    ttl_minutes: str = Form(str(DEFAULT_TTL_MINUTES)),
    csrf_token: str = Form(""),
    scopes: list[str] = Form(default=[]),
):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    if not session.get("csrf") or session.get("csrf") != csrf_token:
        return _forbidden_page()

    clean_name = " ".join(name.split()).strip()[:80]
    clean_scopes = normalize_scopes(scopes)
    try:
        ttl = int(str(ttl_minutes).strip())
    except ValueError:
        ttl = 0
    if not clean_name:
        return _render_keys(
            request,
            session,
            error="请填写临时 Key 的用途或领取人备注。",
            status_code=400,
            form_name=name,
            form_ttl=ttl if ttl > 0 else DEFAULT_TTL_MINUTES,
            selected_scopes=clean_scopes,
        )
    if not (MIN_TTL_MINUTES <= ttl <= MAX_TTL_MINUTES):
        return _render_keys(
            request,
            session,
            error=f"有效期需在 {MIN_TTL_MINUTES}～{MAX_TTL_MINUTES} 分钟之间。",
            status_code=400,
            form_name=clean_name,
            form_ttl=ttl if ttl > 0 else DEFAULT_TTL_MINUTES,
            selected_scopes=clean_scopes,
        )
    if not clean_scopes:
        return _render_keys(
            request,
            session,
            error="至少勾选一项权限范围。",
            status_code=400,
            form_name=clean_name,
            form_ttl=ttl,
            selected_scopes=[],
        )

    key, prefix, key_hash = generate_agent_api_key()
    expires_at = now_naive() + timedelta(minutes=ttl)
    try:
        store = request.app.state.store
        store.create_agent_api_key(
            name=clean_name,
            key_prefix=prefix,
            key_hash=key_hash,
            scopes=clean_scopes,
            expires_at=expires_at,
            created_by=str(session.get("u") or "") or None,
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("创建 Agent 临时 Key 失败")
        return _render_keys(
            request,
            session,
            error=f"创建失败：{exc}",
            status_code=500,
            form_name=clean_name,
            form_ttl=ttl,
            selected_scopes=clean_scopes,
        )
    log.info("生成 Agent 临时 Key：name=%s scopes=%s ttl=%s", clean_name, ",".join(clean_scopes), ttl)
    return _render_keys(
        request,
        session,
        new_key=key,
        new_key_name=clean_name,
        form_name="",
        form_ttl=DEFAULT_TTL_MINUTES,
        selected_scopes=DEFAULT_AGENT_SCOPES,
    )


@router.post("/admin/agent-keys/{key_id}/revoke")
async def agent_keys_revoke(request: Request, key_id: int, csrf_token: str = Form("")):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    if not session.get("csrf") or session.get("csrf") != csrf_token:
        return _forbidden_page()
    try:
        revoked = request.app.state.store.revoke_agent_api_key(key_id)
    except Exception as exc:  # noqa: BLE001
        log.exception("吊销 Agent 临时 Key 失败")
        return _render_keys(request, session, error=f"吊销失败：{exc}", status_code=500)
    return RedirectResponse(url="/admin/agent-keys?revoked=1" if revoked else "/admin/agent-keys?revoked=missing", status_code=303)