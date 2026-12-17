"""Web 管理后台：登录、消息列表/详情/删除、标题管理。"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ..ip_policy import resolve_client_ip
from ..timeutil import now_naive, today_4am_naive
from ..web import templates
from ..web_auth import (
    COOKIE_NAME,
    create_session,
    load_session,
    verify_credentials,
    verify_csrf,
)

log = logging.getLogger("webhook_hub.admin")

router = APIRouter()

PER_PAGE = 20

NOTICES = {
    "saved": "更改已保存。",
    "created": "标题已创建。",
    "deleted": "消息已删除。",
    "title_deleted": "标题已删除。",
}


# ---------- 通用辅助 ----------
def _session(request: Request) -> dict | None:
    settings = request.app.state.settings
    return load_session(request.cookies.get(COOKIE_NAME), settings.session_secret, settings.session_max_age)


def _login_redirect(request: Request) -> RedirectResponse:
    next_path = request.url.path or "/admin"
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


def _safe_next(next_path: str | None) -> str:
    if next_path and next_path.startswith("/admin") and not next_path.startswith("//"):
        return next_path
    return "/admin"


def _client_ip(request: Request) -> str | None:
    settings = request.app.state.settings
    peer = request.client.host if request.client else None
    return resolve_client_ip(request.headers, peer, settings.trust_proxy_headers)


def _parse_dt(value: str | None) -> datetime | None:
    if not value or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip())
    except ValueError:
        return None


def _build_url(base_params: dict[str, str], **overrides) -> str:
    params = dict(base_params)
    params.update(overrides)
    clean = {k: v for k, v in params.items() if v not in (None, "", 0, "0")}
    return "/admin" + (("?" + urlencode(clean)) if clean else "")


# ---------- 登录 / 退出 ----------
@router.get("/admin/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "/admin"):
    if _session(request):
        return RedirectResponse(url=_safe_next(next), status_code=303)
    return templates.TemplateResponse(request, "login.html", {"error": None, "next": _safe_next(next), "username": ""})


@router.post("/admin/login", response_class=HTMLResponse)
async def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/admin"),
):
    settings = request.app.state.settings
    if not verify_credentials(username, password, settings.admin_username, settings.admin_password):
        log.warning("管理后台登录失败：username=%s ip=%s", username, _client_ip(request))
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "账号或密码不正确，请重新输入。", "next": _safe_next(next), "username": username},
            status_code=401,
        )
    cookie_value, _ = create_session(username, settings.session_secret)
    log.info("管理后台登录成功：username=%s ip=%s", username, _client_ip(request))
    response = RedirectResponse(url=_safe_next(next), status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        cookie_value,
        max_age=settings.session_max_age,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return response


@router.post("/admin/logout")
async def logout(request: Request, csrf_token: str = Form("")):
    session = _session(request)
    if not session or not verify_csrf(session, csrf_token):
        return _forbidden_page()
    response = RedirectResponse(url="/admin/login", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


# ---------- 消息列表 ----------
@router.get("/admin", response_class=HTMLResponse)
async def messages_page(
    request: Request,
    source: str = "",
    keyword: str = "",
    since: str = "",
    until: str = "",
    page: int = 1,
    notice: str = "",
    count: str = "",
):
    session = _session(request)
    if not session:
        return _login_redirect(request)

    settings = request.app.state.settings
    store = request.app.state.store

    notice_text = NOTICES.get(notice)
    if notice == "cleaned":
        notice_text = f"已清理 {count or '0'} 条过期消息。"

    source = (source or "").strip()
    keyword = (keyword or "").strip()
    since = (since or "").strip()
    until = (until or "").strip()
    since_dt = _parse_dt(since)
    until_dt = _parse_dt(until)
    page = max(1, int(page or 1))

    error_text = None
    titles: list[dict] = []
    messages: list[dict] = []
    total = 0
    try:
        titles = store.list_titles()
        messages, total = store.list_messages(
            source=source or None,
            since=since_dt,
            until=until_dt,
            keyword=keyword or None,
            page=page,
            per_page=PER_PAGE,
        )
    except Exception as exc:  # noqa: BLE001
        log.error("查询消息列表失败: %s", exc)
        error_text = "数据库暂时不可用，请稍后重试。"

    total_pages = max(1, math.ceil(total / PER_PAGE))
    if page > total_pages and total > 0:
        page = total_pages

    base = {"source": source, "keyword": keyword, "since": since, "until": until}
    now = now_naive()

    def fmt_local(dt: datetime) -> str:
        return dt.strftime("%Y-%m-%dT%H:%M")

    presets = [
        ("全部时间", "", ""),
        ("今天 4 点后", fmt_local(today_4am_naive(now)), ""),
        ("近 24 小时", fmt_local(now - timedelta(hours=24)), ""),
        ("近 7 天", fmt_local(now - timedelta(days=7)), ""),
    ]
    quick = []
    for label, preset_since, preset_until in presets:
        url = _build_url(base, since=preset_since, until=preset_until)
        quick.append({"label": label, "url": url, "active": since == preset_since and until == preset_until})

    prev_url = _build_url(base, page=page - 1) if page > 1 else None
    next_url = _build_url(base, page=page + 1) if page < total_pages else None

    return templates.TemplateResponse(
        request,
        "messages.html",
        {
            "active": "messages",
            "session": session,
            "notice": notice_text,
            "error": error_text,
            "messages": messages,
            "total": total,
            "page": page,
            "total_pages": total_pages,
            "titles": titles,
            "filters": {"source": source, "keyword": keyword, "since": since, "until": until},
            "quick": quick,
            "prev_url": prev_url,
            "next_url": next_url,
            "retention_days": settings.retention_days,
        },
    )


@router.get("/admin/messages/{message_id}", response_class=HTMLResponse)
async def message_detail(request: Request, message_id: int):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    store = request.app.state.store
    try:
        message = store.get_message(message_id)
    except Exception as exc:  # noqa: BLE001
        log.error("读取消息 %s 失败: %s", message_id, exc)
        return RedirectResponse(url="/admin", status_code=303)
    if not message:
        return RedirectResponse(url="/admin", status_code=303)
    return templates.TemplateResponse(
        request,
        "message_detail.html",
        {"active": "messages", "session": session, "notice": None, "error": None, "message": message, "back_query": ""},
    )


@router.post("/admin/messages/{message_id}/delete")
async def message_delete(request: Request, message_id: int, csrf_token: str = Form("")):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    if not verify_csrf(session, csrf_token):
        return _forbidden_page()
    store = request.app.state.store
    try:
        store.delete_message(message_id)
    except Exception as exc:  # noqa: BLE001
        log.error("删除消息 %s 失败: %s", message_id, exc)
        return RedirectResponse(url="/admin?notice=", status_code=303)
    log.info("管理后台删除了消息 %s（操作人 %s）", message_id, session.get("u"))
    return RedirectResponse(url="/admin?notice=deleted", status_code=303)


@router.post("/admin/cleanup")
async def cleanup_now(request: Request, csrf_token: str = Form("")):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    if not verify_csrf(session, csrf_token):
        return _forbidden_page()
    settings = request.app.state.settings
    store = request.app.state.store
    try:
        deleted = store.cleanup_expired(settings.retention_days)
    except Exception as exc:  # noqa: BLE001
        log.error("清理过期消息失败: %s", exc)
        return RedirectResponse(url="/admin", status_code=303)
    log.info("管理后台手动清理过期消息 %s 条（保留 %s 天）", deleted, settings.retention_days)
    return RedirectResponse(url=f"/admin?notice=cleaned&count={deleted}", status_code=303)