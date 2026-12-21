from __future__ import annotations

import base64
import json

from app.message_view import (
    body_has_image,
    clean_summary,
    decode_image_value,
    extract_images,
    pretty_json_redacted,
)

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _jpeg_bytes() -> bytes:
    return b"\xff\xd8\xff\xe0" + b"\x00" * 120


def test_extract_raw_base64_jpeg_from_screenshot_field():
    b64 = base64.b64encode(_jpeg_bytes()).decode("ascii")
    body = json.dumps({"event": "group.start", "screenshot": b64}, ensure_ascii=False)
    images = extract_images(body)
    assert len(images) == 1
    assert images[0]["field"] == "screenshot"
    assert images[0]["mime"] == "image/jpeg"
    assert images[0]["bytes"] == _jpeg_bytes()


def test_extract_data_uri_png_and_nested_list():
    uri = "data:image/png;base64," + base64.b64encode(PNG_1X1).decode("ascii")
    body = json.dumps({"data": {"attachments": [{"img": uri}]}})
    images = extract_images(body)
    assert len(images) == 1
    assert images[0]["field"] == "data.attachments[0].img"
    assert images[0]["mime"] == "image/png"
    assert images[0]["bytes"] == PNG_1X1


def test_decode_rejects_non_image_and_plain_text():
    assert decode_image_value("hello world") is None
    assert decode_image_value("data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=") is None
    assert extract_images("not json") == []
    assert extract_images("") == []


def test_body_has_image_detects_markers():
    assert body_has_image('{"screenshot":"' + base64.b64encode(_jpeg_bytes()).decode() + '"}')
    assert not body_has_image('{"msg":"已领取"}')


def test_pretty_json_redacted_hides_base64():
    b64 = base64.b64encode(_jpeg_bytes()).decode("ascii")
    raw = json.dumps({"event": "group.start", "screenshot": b64, "result": 0})
    pretty = pretty_json_redacted(raw)
    assert "已在上方展示" in pretty
    assert b64 not in pretty
    assert '"result": 0' in pretty
    # 非 JSON 原样返回
    assert pretty_json_redacted("plain text") == "plain text"


def test_clean_summary_collapses_long_base64():
    text = '{"event":"x","screenshot":"' + "A" * 120 + '"}'
    cleaned = clean_summary(text)
    assert "[图片/长数据]" in cleaned
    assert "A" * 110 not in cleaned