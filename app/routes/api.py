"""青龙脚本使用的只读查询 API：GET /api/messages。"""
from __future__ import annotations

import hmac
import logging
from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..security import candidate_dynamic_tokens
from ..timeutil import now_tz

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
    """查询消息。

    鉴权（任一通过即可）：
    - 全局 READ_API_TOKEN（可查询所有来源，未配置时该全局通道关闭）；
    - 指定 source 且该标题配置了独立查询 Token 时：用该标题的静态/动态查询 Token。
    """
    settings = request.app.state.settings
    store = request.app.state.store
    global_token = settings.read_api_token
    provided = _provided_token(request, token)
    source_clean = (source or "").strip()

    configured = bool(global_token)
    authorized = bool(global_token and provided and hmac.compare_digest(provided, global_token))

    title_row = None
    if not authorized and source_clean:
        try:
            title_row = store.get_title(source_clean)
        except Exception as exc:  # noqa: BLE001
            log.error("API 查询标题 %s 配置失败: %s", source_clean, exc)
            return JSONResponse(status_code=503, content={"ok": False, "error": "storage unavailable"})

    if not authorized and title_row:
        mode = title_row.get("read_token_mode") or "global"
        if mode == "static":
            expected = title_row.get("read_token") or ""
            if expected:
                configured = True
                if provided and hmac.compare_digest(provided, expected):
                    authorized = True
        elif mode == "dynamic":
            configured = True
            if provided:
                title = title_row.get("title") or source_clean
                for cand in candidate_dynamic_tokens(title, title_row.get("read_dynamic_rule"), now_tz()):
                    if hmac.compare_digest(provided, cand):
                        authorized = True
                        break

    if not configured:
        return JSONResponse(status_code=503, content={"ok": False, "error": "read api not configured"})
    if not authorized:
        return JSONResponse(status_code=401, content={"ok": False, "error": "invalid token"})

    since_dt = _parse_dt(since)
    until_dt = _parse_dt(until)
    if since and since_dt is None:
        return JSONResponse(status_code=400, content={"ok": False, "error": "invalid since (use ISO time, e.g. 2026-12-18T04:00:00)"})
    if until and until_dt is None:
        return JSONResponse(status_code=400, content={"ok": False, "error": "invalid until (use ISO time, e.g. 2026-12-18T04:00:00)"})

    limit = max(1, min(500, int(limit or 100)))
    try:
        rows = store.list_messages_full(
            source=source_clean or None,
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