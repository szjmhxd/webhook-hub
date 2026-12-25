"""Web 管理后台：登录、消息列表/详情/删除、标题管理。"""
from __future__ import annotations

import json
import logging
import math
import re
from datetime import datetime, timedelta
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from ..ip_policy import resolve_client_ip, validate_ip_list
from ..message_view import (
    clean_summary,
    extract_images,
    extract_key_fields,
    format_display_fields,
    format_image_fields,
    top_level_json_keys,
    validate_display_fields,
    validate_image_fields,
)
from ..security import (
    compute_dynamic_token,
    generate_static_token,
    mask_token,
    next_change,
    normalize_dynamic_rule,
)
from ..timeutil import now_naive, now_tz, today_4am_naive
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
    "created": "会话已创建。",
    "deleted": "消息已删除。",
    "title_deleted": "会话已删除。",
    "defaults_saved": "首页默认筛选已保存。",
}

DEFAULT_FILTER_SETTING_KEY = "message_filters"
DEFAULT_FILTER_PRESETS = {
    "all": "全部时间",
    "today": "今天 4 点后",
    "24h": "近 24 小时",
    "7d": "近 7 天",
}


def _load_default_filters(store) -> dict[str, str]:
    """读取首页默认消息筛选配置，读取失败时退回显示全部消息。"""
    defaults = {"source": "", "keyword": "", "preset": "all"}
    getter = getattr(store, "get_setting", None)
    if not callable(getter):
        return defaults
    try:
        raw = getter(DEFAULT_FILTER_SETTING_KEY)
    except Exception as exc:  # noqa: BLE001
        log.warning("读取默认筛选配置失败: %s", exc)
        return defaults
    if not raw:
        return defaults
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return defaults
    if not isinstance(data, dict):
        return defaults
    preset = str(data.get("preset") or "all")
    if preset not in DEFAULT_FILTER_PRESETS:
        preset = "all"
    defaults["source"] = str(data.get("source") or "").strip()
    defaults["keyword"] = str(data.get("keyword") or "").strip()
    defaults["preset"] = preset
    return defaults


def _default_preset_since(preset: str, now: datetime) -> datetime | None:
    if preset == "today":
        return today_4am_naive(now)
    if preset == "24h":
        return now - timedelta(hours=24)
    if preset == "7d":
        return now - timedelta(days=7)
    return None


def _default_filter_summary(defaults: dict[str, str], titles: list[dict]) -> str:
    source = defaults.get("source") or ""
    keyword = defaults.get("keyword") or ""
    preset = defaults.get("preset") or "all"
    if not source and not keyword and preset == "all":
        return "当前：显示全部消息"
    parts: list[str] = []
    if source:
        title_name = next((t.get("display_name") for t in titles if t.get("title") == source), None)
        parts.append(f"会话：{title_name or source}")
    if keyword:
        parts.append(f"关键字：{keyword}")
    if preset != "all":
        parts.append(DEFAULT_FILTER_PRESETS.get(preset, preset))
    return "当前：" + " · ".join(parts)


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
    # 限流 key 使用直连对端 IP（不信任可伪造的 X-Forwarded-For），避免伪造请求头绕过登录限流
    limiter = getattr(request.app.state, "login_limiter", None)
    limiter_key = request.client.host if request.client else "unknown"
    if limiter is not None:
        wait = limiter.retry_after(limiter_key)
        if wait > 0:
            response = templates.TemplateResponse(
                request,
                "login.html",
                {
                    "error": f"登录失败次数过多，请 {wait} 秒后再试。",
                    "next": _safe_next(next),
                    "username": username,
                },
                status_code=429,
            )
            response.headers["Retry-After"] = str(wait)
            return response
    if not verify_credentials(username, password, settings.admin_username, settings.admin_password):
        if limiter is not None:
            limiter.record_failure(limiter_key)
        log.warning("管理后台登录失败：username=%s ip=%s", username, _client_ip(request))
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "账号或密码不正确，请重新输入。", "next": _safe_next(next), "username": username},
            status_code=401,
        )
    if limiter is not None:
        limiter.reset(limiter_key)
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
        secure=bool(settings.cookie_secure),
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
    fragment: str = "",
):
    session = _session(request)
    if not session:
        return _login_redirect(request)

    settings = request.app.state.settings
    store = request.app.state.store

    notice_text = NOTICES.get(notice)
    if notice == "cleaned":
        notice_text = f"已清理 {count or '0'} 条过期消息。"
    error_text = "默认筛选保存失败：数据库暂时不可用，请稍后重试。" if notice == "defaults_failed" else None

    source = (source or "").strip()
    keyword = (keyword or "").strip()
    since = (since or "").strip()
    until = (until or "").strip()
    page = max(1, int(page or 1))
    now = now_naive()

    def fmt_local(dt: datetime) -> str:
        return dt.strftime("%Y-%m-%dT%H:%M")

    default_filters = _load_default_filters(store)
    explicit_filters = any(
        key in request.query_params for key in ("source", "keyword", "since", "until", "page")
    )
    if not explicit_filters:
        # 首次进入 /admin（未带任何筛选参数）时应用首页默认筛选
        source = default_filters["source"]
        keyword = default_filters["keyword"]
        preset_since = _default_preset_since(default_filters["preset"], now)
        since = fmt_local(preset_since) if preset_since else ""
        until = ""

    since_dt = _parse_dt(since)
    until_dt = _parse_dt(until)

    titles: list[dict] = []
    messages: list[dict] = []
    total = 0
    try:
        titles = store.list_titles()
        fields_by_source = {
            t["title"]: t.get("display_fields") or []
            for t in titles
            if t.get("display_fields")
        }
        image_fields_by_source = {
            t["title"]: t.get("image_fields") or []
            for t in titles
            if t.get("image_fields")
        }
        messages, total = store.list_messages(
            source=source or None,
            since=since_dt,
            until=until_dt,
            keyword=keyword or None,
            page=page,
            per_page=PER_PAGE,
            fields_by_source=fields_by_source or None,
            image_fields_by_source=image_fields_by_source or None,
        )
    except Exception as exc:  # noqa: BLE001
        log.error("查询消息列表失败: %s", exc)
        error_text = "数据库暂时不可用，请稍后重试。"

    for m in messages:
        m["summary"] = clean_summary(m.get("summary"))
        m["has_image"] = bool(m.get("has_image"))
        m.setdefault("key_fields", [])
        if "image_items" not in m:
            m["image_items"] = [{"index": 0, "field": ""}] if m["has_image"] else []

    total_pages = max(1, math.ceil(total / PER_PAGE))
    if page > total_pages and total > 0:
        page = total_pages

    base = {"source": source, "keyword": keyword, "since": since, "until": until}
    presets = [
        ("all", "全部时间", "", ""),
        ("today", "今天 4 点后", fmt_local(today_4am_naive(now)), ""),
        ("24h", "近 24 小时", fmt_local(now - timedelta(hours=24)), ""),
        ("7d", "近 7 天", fmt_local(now - timedelta(days=7)), ""),
    ]
    quick = []
    for preset_key, label, preset_since, preset_until in presets:
        url = _build_url(base, since=preset_since, until=preset_until)
        quick.append({"label": label, "url": url, "active": since == preset_since and until == preset_until})

    prev_url = _build_url(base, page=page - 1) if page > 1 else None
    next_url = _build_url(base, page=page + 1) if page < total_pages else None
    default_preset_options = [
        {"value": key, "label": label} for key, label in DEFAULT_FILTER_PRESETS.items()
    ]

    context = {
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
        "default_filters": default_filters,
        "default_preset_options": default_preset_options,
        "default_filter_summary": _default_filter_summary(default_filters, titles),
        "all_messages_url": "/admin?source=&keyword=&since=&until=",
    }
    if fragment == "1":
        # 自动刷新只取消息列表片段，避免整页刷新关闭筛选设置弹层、丢失滚动位置
        return templates.TemplateResponse(request, "_messages_panel.html", context)
    return templates.TemplateResponse(request, "messages.html", context)


@router.post("/admin/defaults")
async def save_default_filters(
    request: Request,
    default_source: str = Form(""),
    default_keyword: str = Form(""),
    default_preset: str = Form("all"),
    default_action: str = Form("save"),
    csrf_token: str = Form(""),
):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    if not verify_csrf(session, csrf_token):
        return _forbidden_page()
    store = request.app.state.store
    if default_action == "clear":
        data = {"source": "", "keyword": "", "preset": "all"}
    else:
        source = (default_source or "").strip()
        keyword = (default_keyword or "").strip()
        preset = (default_preset or "all").strip()
        if preset not in DEFAULT_FILTER_PRESETS:
            preset = "all"
        data = {"source": source, "keyword": keyword[:100], "preset": preset}
    try:
        setter = getattr(store, "set_setting", None)
        if callable(setter):
            setter(DEFAULT_FILTER_SETTING_KEY, json.dumps(data, ensure_ascii=False), session.get("u"))
    except Exception as exc:  # noqa: BLE001
        log.error("保存默认筛选配置失败: %s", exc)
        return RedirectResponse(url="/admin?source=&keyword=&since=&until=&notice=defaults_failed", status_code=303)
    log.info("管理后台更新首页默认筛选：%s（操作人 %s）", data, session.get("u"))
    return RedirectResponse(url="/admin?notice=defaults_saved", status_code=303)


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
    title_row = _title_for_source(store, message.get("source") or "")
    display_fields = title_row.get("display_fields") or []
    image_fields = title_row.get("image_fields") or []
    images = [
        {"field": img["field"], "mime": img["mime"], "size": img["size"]}
        for img in extract_images(message.get("body"), image_fields)
    ]
    key_fields = extract_key_fields(message.get("body"), display_fields, max_len=None)
    return templates.TemplateResponse(
        request,
        "message_detail.html",
        {
            "active": "messages",
            "session": session,
            "notice": None,
            "error": None,
            "message": message,
            "images": images,
            "key_fields": key_fields,
            "display_fields": display_fields,
            "image_fields": image_fields,
            "back_query": "",
        },
    )


def _title_for_source(store, source: str) -> dict:
    """读取消息所属会话的配置；会话不存在或读取失败时返回空配置。"""
    get_title = getattr(store, "get_title", None)
    if not callable(get_title) or not source:
        return {}
    try:
        return get_title(source) or {}
    except Exception as exc:  # noqa: BLE001
        log.error("读取会话 %s 配置失败: %s", source, exc)
        return {}


@router.get("/admin/messages/{message_id}/images/{image_index}")
async def message_image(request: Request, message_id: int, image_index: int):
    """返回消息里内嵌的第 image_index 张图片（仅登录后可访问）。"""
    session = _session(request)
    if not session:
        return JSONResponse(status_code=401, content={"ok": False, "error": "unauthorized"})
    store = request.app.state.store
    try:
        message = store.get_message(message_id)
    except Exception as exc:  # noqa: BLE001
        log.error("读取消息 %s 图片失败: %s", message_id, exc)
        return JSONResponse(status_code=503, content={"ok": False, "error": "storage unavailable"})
    if not message:
        return JSONResponse(status_code=404, content={"ok": False, "error": "not found"})
    title_row = _title_for_source(store, message.get("source") or "")
    images = extract_images(message.get("body"), title_row.get("image_fields") or [])
    if image_index < 0 or image_index >= len(images):
        return JSONResponse(status_code=404, content={"ok": False, "error": "image not found"})
    img = images[image_index]
    return Response(
        content=img["bytes"],
        media_type=img["mime"],
        headers={
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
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
    log.info("管理后台手动清理过期消息 %s 条（按标题保留规则，未单独设置的保留 %s 天）", deleted, settings.retention_days)
    return RedirectResponse(url=f"/admin?notice=cleaned&count={deleted}", status_code=303)


# ---------- 标题管理 ----------
TITLE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TOKEN_MODES = ("off", "static", "dynamic")
IP_POLICIES = ("none", "whitelist", "blacklist")
TIMEZONE_OPTIONS = ["Asia/Shanghai", "UTC", "Asia/Tokyo", "Asia/Singapore", "Europe/London", "America/New_York"]
DATE_FORMAT_OPTIONS = [
    ("YYYYMMDD", "YYYYMMDD（默认，每天更换）"),
    ("YYYY-MM-DD", "YYYY-MM-DD（每天更换）"),
    ("YYYYMMDDHH", "YYYYMMDDHH（每小时更换）"),
    ("YYYYMMDDHHmm", "YYYYMMDDHHmm（每分钟更换）"),
]
ALGORITHM_OPTIONS = [("HMAC-SHA256", "HMAC-SHA256（默认）"), ("HMAC-SHA1", "HMAC-SHA1")]
TOKEN_LENGTH_OPTIONS = [("32", "32 位（默认）"), ("64", "64 位（完整）")]


def _enrich_title(row: dict, base_url: str, now: datetime, global_retention_days: int = 30) -> dict:
    """为页面补充展示字段：接收 URL、当前动态 Token、下次更换时间戳等。"""
    item = dict(row)
    mode = row.get("token_mode") or "static"
    item["token_mode_label"] = {"off": "校验关闭", "static": "静态 Token", "dynamic": "动态 Token"}.get(mode, mode)
    item["ip_policy_label"] = {"none": "不限 IP", "whitelist": "IP 白名单", "blacklist": "IP 黑名单"}.get(
        row.get("ip_policy") or "none", "不限 IP"
    )
    retention = row.get("retention_days")
    if retention is None:
        item["retention_label"] = f"保留：全局 {global_retention_days} 天"
    elif int(retention) <= 0:
        item["retention_label"] = "保留：永久"
    else:
        item["retention_label"] = f"保留：{int(retention)} 天"
    current_token = None
    deadline = None
    if mode == "dynamic":
        rule = normalize_dynamic_rule(row.get("dynamic_rule"), row["title"])
        item["rule"] = rule
        current_token = compute_dynamic_token(row["title"], rule, now)
        _, seconds = next_change(rule, row["title"], now)
        deadline = int(now.timestamp()) + seconds
    elif mode == "static":
        current_token = row.get("token") or ""
    item["current_token"] = current_token
    item["masked_token"] = mask_token(row.get("token")) if mode == "static" else ""
    base_path = f"/hook/{row['title']}"
    item["plain_url"] = base_url + base_path
    if mode == "off" or not row.get("token_in_path"):
        item["path_url"] = item["plain_url"]
        item["masked_path_url"] = item["plain_url"]
    elif mode == "static":
        # 静态 Token 默认脱敏：URL 输入框只显示首尾各 4 位；完整 URL 通过「复制完整 URL」按钮在浏览器端拼出
        masked = mask_token(current_token)
        item["path_url"] = f"{base_url}{base_path}/{masked}"
        item["masked_path_url"] = item["path_url"]
    else:
        item["path_url"] = f"{base_url}{base_path}/{current_token}"
        item["masked_path_url"] = item["path_url"]
    item["deadline"] = deadline
    read_mode = row.get("read_token_mode") or "global"
    item["read_token_mode_label"] = "查询：" + {
        "global": "仅全局 Token",
        "static": "独立静态",
        "dynamic": "独立动态",
    }.get(read_mode, read_mode)
    item["display_fields"] = row.get("display_fields") or []
    item["display_fields_text"] = "、".join(item["display_fields"])
    item["image_fields"] = row.get("image_fields") or []
    item["image_fields_text"] = "、".join(item["image_fields"])
    item["read_current_token"] = None
    item["read_masked_token"] = ""
    item["read_deadline"] = None
    item["read_rule"] = None
    if read_mode == "static":
        item["read_masked_token"] = mask_token(row.get("read_token")) if row.get("read_token") else "未设置"
    elif read_mode == "dynamic":
        read_rule = normalize_dynamic_rule(row.get("read_dynamic_rule"), row["title"])
        item["read_rule"] = read_rule
        item["read_current_token"] = compute_dynamic_token(row["title"], read_rule, now)
        _, read_seconds = next_change(read_rule, row["title"], now)
        item["read_deadline"] = int(now.timestamp()) + read_seconds
    return item


def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _form_values(row: dict | None, defaults: dict | None = None) -> dict:
    """把数据库行转换成表单回填用的字典。"""
    dv = defaults or {}
    row = row or {}
    rule = normalize_dynamic_rule(row.get("dynamic_rule"), row.get("title") or dv.get("title") or "")
    read_rule = normalize_dynamic_rule(row.get("read_dynamic_rule"), row.get("title") or dv.get("title") or "")
    retention = row.get("retention_days")
    if "retention_mode" in dv:
        retention_mode = dv["retention_mode"]
    elif retention is None:
        retention_mode = "global"
    elif int(retention) <= 0:
        retention_mode = "forever"
    else:
        retention_mode = "custom"
    retention_days_value = dv.get(
        "retention_days",
        str(int(retention)) if retention not in (None, 0) else "30",
    )
    values = {
        "title": dv.get("title", row.get("title", "")),
        "display_name": dv.get("display_name", row.get("display_name") or ""),
        "enabled": dv.get("enabled", bool(row.get("enabled", True))),
        "token_mode": dv.get("token_mode", row.get("token_mode") or "static"),
        "token": dv.get("token", ""),
        "token_in_path": dv.get("token_in_path", bool(row.get("token_in_path", True))),
        "token_in_header": dv.get("token_in_header", bool(row.get("token_in_header", False))),
        "ip_policy": dv.get("ip_policy", row.get("ip_policy") or "none"),
        "ip_list": dv.get("ip_list", row.get("ip_list") or ""),
        "clear_text": dv.get("clear_text", rule["clear_text"] if row else ""),
        "date_tz": dv.get("date_tz", rule["date_tz"]),
        "date_format": dv.get("date_format", rule["date_format"]),
        "algorithm": dv.get("algorithm", rule["algorithm"]),
        "token_length": str(dv.get("token_length", rule["token_length"])),
        "window": str(dv.get("window", rule["window"])),
        "retention_mode": retention_mode,
        "retention_days": str(retention_days_value),
        "read_token_mode": dv.get("read_token_mode", row.get("read_token_mode") or "global"),
        "read_token": dv.get("read_token", ""),
        "read_clear_text": dv.get("read_clear_text", read_rule["clear_text"] if row else ""),
        "read_date_tz": dv.get("read_date_tz", read_rule["date_tz"]),
        "read_date_format": dv.get("read_date_format", read_rule["date_format"]),
        "read_algorithm": dv.get("read_algorithm", read_rule["algorithm"]),
        "read_token_length": str(dv.get("read_token_length", read_rule["token_length"])),
        "read_window": str(dv.get("read_window", read_rule["window"])),
        "display_fields": dv.get("display_fields", format_display_fields(row.get("display_fields") or [])),
        "image_fields": dv.get("image_fields", format_image_fields(row.get("image_fields") or [])),
        "signature_enabled": dv.get("signature_enabled", bool(row.get("signature_secret"))),
        "signature_secret": dv.get("signature_secret", ""),
        "signature_window_seconds": str(
            dv.get("signature_window_seconds", row.get("signature_window_seconds") or 300)
        ),
    }
    return values


def _render_title_form(
    request: Request,
    session: dict,
    *,
    mode: str,
    row: dict | None,
    values: dict,
    errors: list[str] | None = None,
    status_code: int = 200,
):
    now = now_tz()
    dynamic_preview = None
    read_dynamic_preview = None
    if row and values.get("token_mode") == "dynamic":
        rule = normalize_dynamic_rule(row.get("dynamic_rule"), row["title"])
        _, seconds = next_change(rule, row["title"], now)
        dynamic_preview = {
            "token": compute_dynamic_token(row["title"], rule, now),
            "deadline": int(now.timestamp()) + seconds,
        }
    if row and values.get("read_token_mode") == "dynamic":
        read_title = values.get("title") or row["title"]
        read_rule = normalize_dynamic_rule(row.get("read_dynamic_rule"), read_title)
        _, read_seconds = next_change(read_rule, read_title, now)
        read_dynamic_preview = {
            "token": compute_dynamic_token(read_title, read_rule, now),
            "deadline": int(now.timestamp()) + read_seconds,
        }
    suggested_fields: list[str] = []
    if row:
        store = request.app.state.store
        list_full = getattr(store, "list_messages_full", None)
        if callable(list_full):
            try:
                latest = list_full(source=row.get("title"), limit=1)
                if latest:
                    suggested_fields = top_level_json_keys(latest[0].get("body"))
            except Exception as exc:  # noqa: BLE001
                log.warning("读取会话 %s 最近消息字段失败: %s", row.get("title"), exc)
    context = {
        "active": "titles",
        "session": session,
        "notice": None,
        "error": None,
        "errors": errors or [],
        "mode": mode,
        "row": row,
        "values": values,
        "suggested_fields": suggested_fields,
        "form_action": "/admin/titles/new" if mode == "new" else f"/admin/titles/{row['id']}/edit",
        "dynamic_preview": dynamic_preview,
        "read_dynamic_preview": read_dynamic_preview,
        "masked_read_current_token": mask_token(row.get("read_token")) if row and row.get("read_token") else "",
        "timezone_options": TIMEZONE_OPTIONS,
        "date_format_options": DATE_FORMAT_OPTIONS,
        "algorithm_options": ALGORITHM_OPTIONS,
        "token_length_options": TOKEN_LENGTH_OPTIONS,
        "masked_current_token": mask_token(row.get("token")) if row and row.get("token") else "",
        "masked_signature_secret": mask_token(row.get("signature_secret"))
        if row and row.get("signature_secret")
        else "",
    }
    return templates.TemplateResponse(request, "title_form.html", context, status_code=status_code)


def _parse_and_validate_title(
    form, existing: dict | None, all_titles: list[dict]
) -> tuple[dict, list[str]]:
    errors: list[str] = []
    title = str(form.get("title") or "").strip()
    display_name = str(form.get("display_name") or "").strip()
    enabled = form.get("enabled") in ("1", "on", "true")
    token_mode = str(form.get("token_mode") or "static").strip()
    token_input = str(form.get("token") or "").strip()
    token_in_path = form.get("token_in_path") in ("1", "on", "true")
    token_in_header = form.get("token_in_header") in ("1", "on", "true")
    ip_policy = str(form.get("ip_policy") or "none").strip()
    ip_list = str(form.get("ip_list") or "").strip()
    retention_mode = str(form.get("retention_mode") or "global").strip()
    retention_input = str(form.get("retention_days") or "").strip()
    retention_days: int | None = None
    read_token_mode = str(form.get("read_token_mode") or "global").strip()
    read_token_input = str(form.get("read_token") or "").strip()
    display_fields_raw = str(form.get("display_fields") or "").strip()
    display_fields, field_error = validate_display_fields(display_fields_raw)
    if field_error:
        errors.append(field_error)
    image_fields_raw = str(form.get("image_fields") or "").strip()
    image_fields, image_field_error = validate_image_fields(image_fields_raw)
    if image_field_error:
        errors.append(image_field_error)
    signature_enabled = form.get("signature_enabled") in ("1", "on", "true")
    signature_secret_input = str(form.get("signature_secret") or "").strip()
    signature_window_raw = str(form.get("signature_window_seconds") or "300").strip()
    signature_secret: str | None = None
    signature_window_seconds = 300
    if signature_enabled:
        if signature_secret_input:
            if len(signature_secret_input) < 16 or len(signature_secret_input) > 128:
                errors.append("签名密钥需为 16~128 位随机字符串。")
            else:
                signature_secret = signature_secret_input
        elif existing and existing.get("signature_secret"):
            signature_secret = existing.get("signature_secret")  # 留空表示不修改
        else:
            errors.append("启用请求签名校验时，请填写至少 16 位签名密钥。")
        try:
            signature_window_seconds = int(signature_window_raw)
        except ValueError:
            signature_window_seconds = -1
        if signature_window_seconds < 30 or signature_window_seconds > 3600:
            errors.append("签名时间戳窗口需为 30~3600 秒的整数。")
            signature_window_seconds = 300

    if not TITLE_RE.match(title):
        errors.append("会话标识只能包含字母、数字、- 和 _，长度 1~64。")
    elif any(t["title"] == title and (not existing or t["id"] != existing["id"]) for t in all_titles):
        errors.append(f"会话「{title}」已存在，请换一个标识。")

    if token_mode not in TOKEN_MODES:
        errors.append("Token 校验模式无效。")
    if token_mode != "off" and not (token_in_path or token_in_header):
        errors.append("请至少选择一种 Token 传递方式（URL 路径或请求头）。")

    token = None
    if token_mode == "static":
        if existing and existing.get("token_mode") == "static" and not token_input:
            token = existing.get("token")  # 留空表示不修改
        elif not token_input:
            token = generate_static_token()  # 新建留空自动生成
        else:
            if len(token_input) < 16:
                errors.append("静态 Token 至少 16 位，建议点击「生成随机 Token」。")
            token = token_input

    if ip_policy not in IP_POLICIES:
        errors.append("IP 策略无效。")
    if ip_policy in ("whitelist", "blacklist"):
        bad = validate_ip_list(ip_list)
        if bad:
            errors.append("IP 名单中有无法识别的条目：" + "、".join(bad[:5]))
        if ip_policy == "whitelist" and not ip_list:
            errors.append("白名单至少填写一个 IP 或 CIDR 网段。")

    if retention_mode == "forever":
        retention_days = 0
    elif retention_mode == "custom":
        try:
            days_int = int(retention_input)
        except ValueError:
            days_int = -1
        if days_int < 1 or days_int > 3650:
            errors.append("消息保留天数需为 1~3650 的整数。")
        else:
            retention_days = days_int
    elif retention_mode != "global":
        errors.append("消息保留策略无效。")

    rule = normalize_dynamic_rule(
        {
            "clear_text": form.get("clear_text") or "",
            "date_tz": form.get("date_tz") or "Asia/Shanghai",
            "date_format": form.get("date_format") or "YYYYMMDD",
            "algorithm": form.get("algorithm") or "HMAC-SHA256",
            "token_length": form.get("token_length") or "32",
            "window": form.get("window") or "1",
        },
        title or "title",
    )

    # 查询 API Token：跟随全局 / 独立静态 / 独立动态
    if read_token_mode not in ("global", "static", "dynamic"):
        errors.append("查询 Token 模式无效。")
        read_token_mode = "global"
    read_token: str | None = None
    read_rule: dict | None = None
    if read_token_mode == "static":
        if existing and (existing.get("read_token_mode") or "global") == "static" and not read_token_input:
            read_token = existing.get("read_token")
        elif not read_token_input:
            read_token = generate_static_token()
        else:
            if len(read_token_input) < 16:
                errors.append("静态查询 Token 至少 16 位，建议点击「生成随机 Token」。")
            read_token = read_token_input
    elif read_token_mode == "dynamic":
        read_rule = normalize_dynamic_rule(
            {
                "clear_text": form.get("read_clear_text") or "",
                "date_tz": form.get("read_date_tz") or "Asia/Shanghai",
                "date_format": form.get("read_date_format") or "YYYYMMDD",
                "algorithm": form.get("read_algorithm") or "HMAC-SHA256",
                "token_length": form.get("read_token_length") or "32",
                "window": form.get("read_window") or "1",
            },
            title or "title",
        )

    data = {
        "title": title,
        "display_name": display_name,
        "enabled": enabled,
        "token_mode": token_mode,
        "token": token if token_mode == "static" else None,
        "token_in_path": token_in_path,
        "token_in_header": token_in_header,
        "ip_policy": ip_policy,
        "ip_list": ip_list if ip_policy != "none" else "",
        "dynamic_rule": rule if token_mode == "dynamic" else None,
        "retention_days": retention_days,
        "read_token_mode": read_token_mode,
        "read_token": read_token if read_token_mode == "static" else None,
        "read_dynamic_rule": read_rule if read_token_mode == "dynamic" else None,
        "display_fields": display_fields,
        "image_fields": image_fields,
        "signature_secret": signature_secret,
        "signature_window_seconds": signature_window_seconds,
    }
    return data, errors


@router.get("/admin/titles", response_class=HTMLResponse)
async def titles_page(request: Request, notice: str = "", error: str = ""):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    store = request.app.state.store
    error_text = error or None
    rows: list[dict] = []
    try:
        rows = store.list_titles()
    except Exception as exc:  # noqa: BLE001
        log.error("读取标题列表失败: %s", exc)
        error_text = "数据库暂时不可用，请稍后重试。"
    settings = request.app.state.settings
    base_url = _base_url(request)
    now = now_tz()
    titles = [_enrich_title(row, base_url, now, settings.retention_days) for row in rows]
    task_counts: dict[str, int] = {}
    if hasattr(store, "list_tasks"):
        try:
            for task in store.list_tasks():
                task_counts[task.get("title") or ""] = task_counts.get(task.get("title") or "", 0) + 1
        except Exception as exc:  # noqa: BLE001
            log.warning("读取会话定时任务数量失败: %s", exc)
    for t in titles:
        t["task_count"] = task_counts.get(t["title"], 0)
    return templates.TemplateResponse(
        request,
        "titles.html",
        {
            "active": "titles",
            "session": session,
            "notice": NOTICES.get(notice),
            "error": error_text,
            "titles": titles,
        },
    )


@router.get("/admin/titles/generate-token")
async def generate_token_api(request: Request):
    session = _session(request)
    if not session:
        return JSONResponse(status_code=401, content={"ok": False, "error": "unauthorized"})
    return {"ok": True, "token": generate_static_token()}


@router.get("/admin/titles/new", response_class=HTMLResponse)
async def title_new_page(request: Request):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    values = _form_values(None)
    return _render_title_form(request, session, mode="new", row=None, values=values)


@router.post("/admin/titles/new", response_class=HTMLResponse)
async def title_new_submit(request: Request):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    form = await request.form()
    if not verify_csrf(session, str(form.get("csrf_token") or "")):
        return _forbidden_page()
    store = request.app.state.store
    try:
        all_titles = store.list_titles()
    except Exception as exc:  # noqa: BLE001
        log.error("读取标题失败: %s", exc)
        all_titles = []
    data, errors = _parse_and_validate_title(form, None, all_titles)
    values = _submitted_values(form)
    if errors:
        return _render_title_form(request, session, mode="new", row=None, values=values, errors=errors, status_code=400)
    try:
        store.create_title(data)
    except Exception as exc:  # noqa: BLE001
        log.error("创建标题失败: %s", exc)
        return _render_title_form(
            request, session, mode="new", row=None, values=values, errors=["保存失败：数据库暂时不可用，请稍后重试。"], status_code=503
        )
    log.info("管理后台创建标题 %s（操作人 %s）", data["title"], session.get("u"))
    return RedirectResponse(url="/admin/titles?notice=created", status_code=303)


@router.get("/admin/titles/{title_id}/edit", response_class=HTMLResponse)
async def title_edit_page(request: Request, title_id: int):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    store = request.app.state.store
    try:
        row = store.get_title_by_id(title_id)
    except Exception as exc:  # noqa: BLE001
        log.error("读取标题 %s 失败: %s", title_id, exc)
        return RedirectResponse(url="/admin/titles", status_code=303)
    if not row:
        return RedirectResponse(url="/admin/titles", status_code=303)
    return _render_title_form(request, session, mode="edit", row=row, values=_form_values(row))


@router.post("/admin/titles/{title_id}/edit", response_class=HTMLResponse)
async def title_edit_submit(request: Request, title_id: int):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    form = await request.form()
    if not verify_csrf(session, str(form.get("csrf_token") or "")):
        return _forbidden_page()
    store = request.app.state.store
    try:
        existing = store.get_title_by_id(title_id)
        all_titles = store.list_titles()
    except Exception as exc:  # noqa: BLE001
        log.error("读取标题 %s 失败: %s", title_id, exc)
        return RedirectResponse(url="/admin/titles", status_code=303)
    if not existing:
        return RedirectResponse(url="/admin/titles", status_code=303)
    data, errors = _parse_and_validate_title(form, existing, all_titles)
    values = _submitted_values(form)
    if errors:
        return _render_title_form(request, session, mode="edit", row=existing, values=values, errors=errors, status_code=400)
    try:
        store.update_title(title_id, data)
    except Exception as exc:  # noqa: BLE001
        log.error("更新标题 %s 失败: %s", title_id, exc)
        return _render_title_form(
            request, session, mode="edit", row=existing, values=values, errors=["保存失败：数据库暂时不可用，请稍后重试。"], status_code=503
        )
    log.info("管理后台更新标题 %s（操作人 %s）", data["title"], session.get("u"))
    return RedirectResponse(url="/admin/titles?notice=saved", status_code=303)


@router.post("/admin/titles/{title_id}/delete")
async def title_delete(request: Request, title_id: int, csrf_token: str = Form("")):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    if not verify_csrf(session, csrf_token):
        return _forbidden_page()
    store = request.app.state.store
    try:
        row = store.get_title_by_id(title_id)
        store.delete_title(title_id)
    except Exception as exc:  # noqa: BLE001
        log.error("删除标题 %s 失败: %s", title_id, exc)
        return RedirectResponse(url="/admin/titles", status_code=303)
    log.info("管理后台删除标题 %s（操作人 %s）", row["title"] if row else title_id, session.get("u"))
    return RedirectResponse(url="/admin/titles?notice=title_deleted", status_code=303)


@router.post("/admin/titles/{title_id}/toggle")
async def title_toggle(request: Request, title_id: int, csrf_token: str = Form("")):
    session = _session(request)
    if not session:
        return _login_redirect(request)
    if not verify_csrf(session, csrf_token):
        return _forbidden_page()
    store = request.app.state.store
    try:
        row = store.get_title_by_id(title_id)
        if row:
            data = dict(row)
            data["enabled"] = not bool(row.get("enabled"))
            store.update_title(title_id, data)
    except Exception as exc:  # noqa: BLE001
        log.error("切换标题 %s 状态失败: %s", title_id, exc)
    return RedirectResponse(url="/admin/titles?notice=saved", status_code=303)


@router.get("/admin/titles/{title_id}/reveal-token")
async def reveal_token_api(request: Request, title_id: int):
    session = _session(request)
    if not session:
        return JSONResponse(status_code=401, content={"ok": False, "error": "unauthorized"})
    store = request.app.state.store
    try:
        row = store.get_title_by_id(title_id)
    except Exception:  # noqa: BLE001
        row = None
    if not row or not row.get("token"):
        return JSONResponse(status_code=404, content={"ok": False, "error": "no static token"})
    return {"ok": True, "token": row["token"]}


@router.get("/admin/titles/{title_id}/reveal-read-token")
async def reveal_read_token_api(request: Request, title_id: int):
    session = _session(request)
    if not session:
        return JSONResponse(status_code=401, content={"ok": False, "error": "unauthorized"})
    store = request.app.state.store
    try:
        row = store.get_title_by_id(title_id)
    except Exception:  # noqa: BLE001
        row = None
    if not row or not row.get("read_token"):
        return JSONResponse(status_code=404, content={"ok": False, "error": "no static read token"})
    return {"ok": True, "token": row["read_token"]}


def _submitted_values(form) -> dict:
    return {
        "read_token_mode": str(form.get("read_token_mode") or "global"),
        "read_token": str(form.get("read_token") or "").strip(),
        "read_clear_text": str(form.get("read_clear_text") or "").strip(),
        "read_date_tz": str(form.get("read_date_tz") or "Asia/Shanghai"),
        "read_date_format": str(form.get("read_date_format") or "YYYYMMDD"),
        "read_algorithm": str(form.get("read_algorithm") or "HMAC-SHA256"),
        "read_token_length": str(form.get("read_token_length") or "32"),
        "read_window": str(form.get("read_window") or "1"),
        "title": str(form.get("title") or "").strip(),
        "display_name": str(form.get("display_name") or "").strip(),
        "enabled": form.get("enabled") in ("1", "on", "true"),
        "token_mode": str(form.get("token_mode") or "static"),
        "token": str(form.get("token") or "").strip(),
        "token_in_path": form.get("token_in_path") in ("1", "on", "true"),
        "token_in_header": form.get("token_in_header") in ("1", "on", "true"),
        "ip_policy": str(form.get("ip_policy") or "none"),
        "ip_list": str(form.get("ip_list") or "").strip(),
        "clear_text": str(form.get("clear_text") or "").strip(),
        "date_tz": str(form.get("date_tz") or "Asia/Shanghai"),
        "date_format": str(form.get("date_format") or "YYYYMMDD"),
        "algorithm": str(form.get("algorithm") or "HMAC-SHA256"),
        "token_length": str(form.get("token_length") or "32"),
        "window": str(form.get("window") or "1"),
        "retention_mode": str(form.get("retention_mode") or "global"),
        "retention_days": str(form.get("retention_days") or ""),
        "display_fields": str(form.get("display_fields") or "").strip(),
        "image_fields": str(form.get("image_fields") or "").strip(),
        "signature_enabled": form.get("signature_enabled") in ("1", "on", "true"),
        "signature_secret": str(form.get("signature_secret") or "").strip(),
        "signature_window_seconds": str(form.get("signature_window_seconds") or "300").strip(),
    }