"""消息内容解析辅助：提取内嵌图片、清理摘要中的 base64 长串。"""
from __future__ import annotations

import base64
import binascii
import json
import re
from typing import Any

MAX_IMAGES = 8
MAX_IMAGE_BYTES = 8 * 1024 * 1024

_DATA_URI_RE = re.compile(r"^data:image/(png|jpeg|jpg|gif|webp);base64,(.+)$", re.IGNORECASE | re.DOTALL)
_RAW_IMAGE_PREFIXES = ("/9j/", "iVBORw0KGgo", "R0lGOD", "UklGR")
_B64_RUN_RE = re.compile(r"[A-Za-z0-9+/]{80,}={0,2}")


def sniff_image_mime(data: bytes) -> str | None:
    """按文件头识别常见位图格式，仅放行浏览器安全展示的位图。"""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def decode_image_value(value: str) -> tuple[bytes, str] | None:
    """尝试把字符串解析成图片：支持 data:image/...;base64 与裸 base64（JPEG/PNG/GIF/WEBP）。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    is_data_uri = text.startswith("data:image/")
    if is_data_uri:
        match = _DATA_URI_RE.match(text)
        if not match:
            return None
        b64 = match.group(2)
    else:
        if len(text) < 64 or not text.startswith(_RAW_IMAGE_PREFIXES):
            return None
        b64 = text
    b64 = re.sub(r"\s+", "", b64)
    if len(b64) > MAX_IMAGE_BYTES * 4 // 3 + 16:
        return None
    try:
        raw = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        return None
    mime = sniff_image_mime(raw)
    if not mime:
        return None
    return raw, mime


def _walk_images(node: Any, path: str, results: list[dict]) -> None:
    if len(results) >= MAX_IMAGES:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            _walk_images(value, f"{path}.{key}" if path else str(key), results)
    elif isinstance(node, list):
        for idx, value in enumerate(node):
            _walk_images(value, f"{path}[{idx}]", results)
    elif isinstance(node, str):
        decoded = decode_image_value(node)
        if decoded:
            raw, mime = decoded
            results.append({"field": path or "body", "mime": mime, "size": len(raw), "bytes": raw})


def extract_images(body_text: str | None) -> list[dict]:
    """从 JSON 消息体中提取内嵌图片，返回 [{field, mime, size, bytes}]。"""
    if not body_text:
        return []
    try:
        obj = json.loads(body_text)
    except (ValueError, TypeError):
        return []
    results: list[dict] = []
    _walk_images(obj, "", results)
    return results


def body_has_image(body_text: str | None) -> bool:
    """快速判断消息体是否可能包含内嵌图片（用于列表页缩略图标记）。"""
    if not body_text:
        return False
    return any(marker in body_text for marker in (*_RAW_IMAGE_PREFIXES, "data:image/"))


def _redact_images_in_node(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _redact_images_in_node(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_redact_images_in_node(v) for v in node]
    if isinstance(node, str):
        decoded = decode_image_value(node)
        if decoded:
            raw, mime = decoded
            return f"[图片 {mime}，{len(raw)} 字节，已在上方展示]"
    return node


def pretty_json_redacted(text: str | None) -> str:
    """格式化 JSON 并省略内嵌图片的 base64 数据，避免原始内容刷屏。"""
    if not text:
        return ""
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return text
    return json.dumps(_redact_images_in_node(obj), ensure_ascii=False, indent=2)


def clean_summary(text: str | None, limit: int = 200) -> str:
    """把摘要里很长的 base64 片段替换为占位文字，并限制长度。"""
    if not text:
        return ""
    cleaned = _B64_RUN_RE.sub("[图片/长数据]", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "…"
    return cleaned