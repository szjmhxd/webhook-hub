"""青龙脚本使用的只读查询 API：GET /api/messages。"""
from __future__ import annotations

import hmac
import logging
from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("webhook_hub.api")

router = APIRouter()


def _parse_dt(value: str | None) -> datetime | None:
    if not value or not value.strip():
        return None
    raw = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    # 统一成 Asia/Shanghai 的无时区本地时间，与数据库 DATETIME 比较
    if dt.tzinfo is not None:
        from ..timeutil import TZ

        dt = dt.astimezone(TZ).replace(tzinfo=None)
    return dt


def _provided_token(request: Request, token_param: str) -> str:
    if token_param:
        return token_param.strip()
    header = request.headers.get("x-read-token")
    if header:
        return header.strip()
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


@router.get("/api/messages")
async def api_messages(
    request: Request,
    source: str = "",
    since: str = "",
    until: str = "",
    keyword: str = "",
    limit: int = 100,
    token: str = "",
):
    settings = request.app.state.settings
    expected = settings.read_api_token
    if not expected:
        return JSONResponse(status_code=503, content={"ok": False, "error": "read api not configured"})

    provided = _provided_token(request, token)
    if not provided or not hmac.compare_digest(provided, expected):
        return JSONResponse(status_code=401, content={"ok": False, "error": "invalid token"})

    since_dt = _parse_dt(since)
    until_dt = _parse_dt(until)
    if since and since_dt is None:
        return JSONResponse(status_code=400, content={"ok": False, "error": "invalid since (use ISO time, e.g. 2026-12-18T04:00:00)"})
    if until and until_dt is None:
        return JSONResponse(status_code=400, content={"ok": False, "error": "invalid until (use ISO time, e.g. 2026-12-18T04:00:00)"})

    limit = max(1, min(500, int(limit or 100)))
    store = request.app.state.store
    try:
        rows = store.list_messages_full(
            source=(source or "").strip() or None,
            since=since_dt,
            until=until_dt,
            keyword=(keyword or "").strip() or None,
            limit=limit,
        )
    except Exception as exc:  # noqa: BLE001
        log.error("API 查询消息失败: %s", exc)
        return JSONResponse(status_code=503, content={"ok": False, "error": "storage unavailable"})

    items = []
    for row in rows:
        item = dict(row)
        received = item.get("received_at")
        if isinstance(received, datetime):
            item["received_at"] = received.strftime("%Y-%m-%d %H:%M:%S")
        items.append(item)
    return {"ok": True, "count": len(items), "items": items}