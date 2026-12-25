"""Webhook 接收接口：POST /hook/<标题> 与 POST /hook/<标题>/<token>。"""
from __future__ import annotations

import logging
import time
from urllib.parse import parse_qsl

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..ip_policy import is_allowed, resolve_client_ip
from ..security import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    extract_provided_token,
    verify_token,
    verify_webhook_signature,
)
from ..timeutil import now_naive

log = logging.getLogger("webhook_hub.hook")

router = APIRouter()


class BodyTooLarge(Exception):
    pass


async def read_limited_body(request: Request, max_bytes: int) -> bytes:
    """流式读取 body，超过上限立即中止（先检查 Content-Length 快速拒绝）。"""
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise BodyTooLarge()
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise BodyTooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


def extract_text_content(content_type: str | None, body_bytes: bytes) -> str:
    """提取可读文本供关键词检索：表单解码成 key=value，其余按 UTF-8 原样保存。"""
    text = body_bytes.decode("utf-8", errors="replace")
    ct = (content_type or "").lower()
    if "application/x-www-form-urlencoded" in ct and text:
        try:
            pairs = parse_qsl(text, keep_blank_values=True)
            if pairs:
                return "\n".join(f"{k}={v}" for k, v in pairs)
        except (ValueError, UnicodeDecodeError):
            pass
    return text


def _json(status_code: int, payload: dict) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=payload)


@router.post("/hook/{title}")
@router.post("/hook/{title}/{token}")
async def receive_hook(request: Request, title: str, token: str | None = None):
    settings = request.app.state.settings
    store = request.app.state.store

    # 1. 标题存在且启用
    try:
        row = store.get_title(title)
    except Exception as exc:  # noqa: BLE001
        log.error("读取标题配置失败: %s", exc)
        return _json(503, {"ok": False, "error": "storage unavailable"})
    if not row or not row.get("enabled"):
        log.warning("拒绝请求：未知或已停用的标题 %s", title)
        return _json(404, {"ok": False, "error": "unknown or disabled title"})

    # 2. IP 黑白名单
    peer_ip = request.client.host if request.client else None
    client_ip = resolve_client_ip(request.headers, peer_ip, settings.trust_proxy_headers)
    if not is_allowed(row.get("ip_policy"), row.get("ip_list"), client_ip):
        log.warning("拒绝请求：标题 %s 来源 IP %s 不在允许范围", title, client_ip)
        return _json(403, {"ok": False, "error": "ip not allowed"})

    # 3. Token 校验
    header_token = request.headers.get("x-webhook-token")
    provided = extract_provided_token(row, token, header_token)
    if not verify_token(row, provided):
        log.warning("拒绝请求：标题 %s Token 校验失败", title)
        return _json(401, {"ok": False, "error": "invalid token"})

    # 4. 读取 body（有大小上限）
    try:
        body_bytes = await read_limited_body(request, settings.max_body_bytes)
    except BodyTooLarge:
        log.warning("拒绝请求：标题 %s body 超过 %s 字节上限", title, settings.max_body_bytes)
        return _json(413, {"ok": False, "error": "payload too large"})

    content_type = request.headers.get("content-type")
    body_text = body_bytes.decode("utf-8", errors="replace")
    text_content = extract_text_content(content_type, body_bytes)

    # 4.5 可选：入站 HMAC 签名 + 时间戳窗口 + 防重放（仅在会话配置了签名密钥时启用）
    signature_secret = row.get("signature_secret")
    if signature_secret:
        try:
            window_seconds = int(row.get("signature_window_seconds") or 300)
        except (TypeError, ValueError):
            window_seconds = 300
        ok, err, status_code = verify_webhook_signature(
            signature_secret,
            window_seconds,
            request.headers.get(TIMESTAMP_HEADER),
            request.headers.get(SIGNATURE_HEADER),
            body_bytes,
            now=time.time(),
            replay_cache=getattr(request.app.state, "replay_cache", None),
            replay_key=row["title"],
        )
        if not ok:
            log.warning("拒绝请求：标题 %s 签名校验失败（%s）", title, err)
            return _json(status_code, {"ok": False, "error": err})

    # 5. 写库（失败返回 5xx，不静默丢数据）
    try:
        message_id = store.insert_message(
            source=row["title"],
            received_at=now_naive(),
            method=request.method,
            content_type=content_type[:255] if content_type else None,
            remote_ip=client_ip,
            body=body_text,
            text_content=text_content,
        )
    except Exception as exc:  # noqa: BLE001
        log.error("写入 MySQL 失败（标题 %s）: %s", title, exc)
        return _json(500, {"ok": False, "error": "storage error"})

    log.info("已接收 webhook：标题=%s id=%s ip=%s bytes=%s", title, message_id, client_ip, len(body_bytes))
    return {"ok": True}