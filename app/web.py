"""模板环境与展示辅助函数。"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.templating import Jinja2Templates

from . import __version__
from .message_view import pretty_json_redacted
from .security import mask_token

BASE_DIR = Path(__file__).resolve().parent

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def pretty_json(text: str | None) -> str:
    """JSON 内容格式化显示；非 JSON 原样返回。"""
    if not text:
        return ""
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return text
    return json.dumps(obj, ensure_ascii=False, indent=2)


def fmt_dt(value) -> str:
    if not value:
        return "—"
    try:
        return value.strftime("%Y-%m-%d %H:%M:%S")
    except AttributeError:
        return str(value)


def fmt_bytes(text) -> str:
    if isinstance(text, int):
        size = text
    else:
        size = len((text or "").encode("utf-8"))
    if size < 1024:
        return f"{size} B"
    return f"{size / 1024:.1f} KB"


def app_version(request) -> str:
    """当前运行版本：优先 Docker 构建注入的短 commit，否则回退包版本号。"""
    app = getattr(request, "app", None)
    settings = getattr(app.state, "settings", None) if app is not None else None
    return getattr(settings, "build_version", "") or __version__


templates.env.globals["app_version"] = app_version
templates.env.filters["pretty_json"] = pretty_json
templates.env.filters["pretty_json_redacted"] = pretty_json_redacted
templates.env.filters["fmt_dt"] = fmt_dt
templates.env.filters["fmt_bytes"] = fmt_bytes
templates.env.globals["mask_token"] = mask_token