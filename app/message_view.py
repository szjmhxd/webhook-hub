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
_PURE_B64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")


def looks_like_image_head(head: str) -> bool:
    """用于列表页快速判断字段值是否是内嵌图片：自动识别 data URI 前缀或无前缀裸 base64。"""
    if not head:
        return False
    text = head.strip()
    if not text:
        return False
    if text.startswith("data:image/"):
        lowered = text.lower()
        return ";base64," in lowered and any(
            lowered.startswith(f"data:image/{fmt};base64,") for fmt in ("png", "jpeg", "jpg", "gif", "webp")
        )
    return text.startswith(_RAW_IMAGE_PREFIXES)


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
        # 没有 data URI 前缀时也自动按裸 base64 尝试；是否真是图片由文件头识别兜底。
        if len(text) < 64:
            return None
        b64 = text
    b64 = re.sub(r"\s+", "", b64)
    if not b64 or len(b64) > MAX_IMAGE_BYTES * 4 // 3 + 16:
        return None
    if not _PURE_B64_RE.match(b64):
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


def extract_images(body_text: str | None, fields: list[str] | None = None) -> list[dict]:
    """从 JSON 消息体中提取内嵌图片，返回 [{field, mime, size, bytes}]。

    fields 为空时自动扫描整条消息；配置了图片字段时只按顺序提取这些字段里的图片
    （字段值可以是单张图片字符串，也可以是图片数组/对象，支持多个字段多张图一起返回）。
    """
    if not body_text:
        return []
    try:
        obj = json.loads(body_text)
    except (ValueError, TypeError):
        return []
    results: list[dict] = []
    clean_fields = split_display_fields(fields) if fields else []
    if clean_fields:
        for field in clean_fields:
            if len(results) >= MAX_IMAGES:
                break
            found, value = get_json_path(obj, field)
            if not found or value is None:
                continue
            _walk_images(value, field, results)
    else:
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


def compact_json_redacted(text: str | None) -> str:
    """紧凑 JSON 并省略图片 base64，供关键词检索保留原始子串匹配语义。"""
    if not text:
        return ""
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return text
    return json.dumps(_redact_images_in_node(obj), ensure_ascii=False)


MAX_FIELDS = 12
_FIELD_NAME_RE = re.compile(r"^[\w\-.]+$", re.UNICODE)


def split_display_fields(raw: Any) -> list[str]:
    """把逗号/换行分隔的字段配置解析成去重后的字段路径列表。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        parts = [str(x) for x in raw]
    else:
        parts = re.split(r"[,，;；\n]+", str(raw))
    fields: list[str] = []
    for part in parts:
        name = part.strip()
        if name.startswith("$."):
            name = name[2:]
        if not name:
            continue
        if name not in fields:
            fields.append(name)
    return fields


def validate_display_fields(raw: Any) -> tuple[list[str], str | None]:
    """校验关键字段配置；返回 (字段列表, 错误文案)。"""
    fields = split_display_fields(raw)
    if len(fields) > MAX_FIELDS:
        return fields, f"关键字段最多填写 {MAX_FIELDS} 个。"
    for name in fields:
        if len(name) > 64 or not _FIELD_NAME_RE.match(name):
            return fields, f"关键字段「{name}」格式无效，只能使用字母、数字、下划线、短横线、点号和中文。"
    return fields, None


def format_display_fields(fields: Any) -> str:
    return ", ".join(split_display_fields(fields))


def validate_image_fields(raw: Any) -> tuple[list[str], str | None]:
    """校验图片字段配置；返回 (字段列表, 错误文案)。"""
    fields = split_display_fields(raw)
    if len(fields) > MAX_FIELDS:
        return fields, f"图片字段最多填写 {MAX_FIELDS} 个。"
    for name in fields:
        if len(name) > 64 or not _FIELD_NAME_RE.match(name):
            return fields, f"图片字段「{name}」格式无效，只能使用字母、数字、下划线、短横线、点号和中文。"
    return fields, None


def format_image_fields(fields: Any) -> str:
    return ", ".join(split_display_fields(fields))


def get_json_path(obj: Any, path: str) -> tuple[bool, Any]:
    """按点路径读取 JSON 字段，列表可用数字下标，如 data.items.0.title。"""
    current = obj
    for segment in path.split("."):
        if isinstance(current, dict):
            if segment not in current:
                return False, None
            current = current[segment]
        elif isinstance(current, list):
            try:
                current = current[int(segment)]
            except (ValueError, IndexError):
                return False, None
        else:
            return False, None
    return True, current


def format_field_value(value: Any, max_len: int | None = 160) -> str:
    if value is None:
        text = ""
    elif isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, str):
        text = value
    elif isinstance(value, (int, float)):
        text = str(value)
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            text = str(value)
    text = re.sub(r"\s+", " ", text).strip()
    if max_len and len(text) > max_len:
        text = text[:max_len] + "…"
    return text


def extract_key_fields(body_text: str | None, fields: list[str], *, max_len: int | None = 160) -> list[dict]:
    """按配置的字段路径提取关键字段值，缺失或空值跳过。"""
    if not body_text or not fields:
        return []
    try:
        obj = json.loads(body_text)
    except (ValueError, TypeError):
        return []
    result: list[dict] = []
    for path in fields:
        found, value = get_json_path(obj, path)
        if not found or value is None:
            continue
        text = format_field_value(value, max_len=max_len)
        if not text:
            continue
        result.append({"path": path, "label": path, "value": text})
    return result


def top_level_json_keys(text: str | None) -> list[str]:
    """返回 JSON 对象的一级字段名，用于编辑页给用户提示可填写的字段。"""
    if not text:
        return []
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return []
    if not isinstance(obj, dict):
        return []
    return [str(key) for key in obj.keys()][:30]


def clean_summary(text: str | None, limit: int = 200) -> str:
    """把摘要里很长的 base64 片段替换为占位文字，并限制长度。"""
    if not text:
        return ""
    cleaned = _B64_RUN_RE.sub("[图片/长数据]", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "…"
    return cleaned