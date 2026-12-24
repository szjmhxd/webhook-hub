from __future__ import annotations

import base64
import json

from app.message_view import (
    body_has_image,
    clean_summary,
    decode_image_value,
    extract_images,
    extract_key_fields,
    pretty_json_redacted,
    split_display_fields,
    top_level_json_keys,
    validate_display_fields,
    validate_image_fields,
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


def test_split_and_validate_display_fields():
    assert split_display_fields("event, result，message; event") == ["event", "result", "message"]
    assert split_display_fields("$.data.title") == ["data.title"]
    assert split_display_fields(["a", "b", "a"]) == ["a", "b"]
    fields, err = validate_display_fields("event, data.title, 名称")
    assert err is None and fields == ["event", "data.title", "名称"]
    _, err = validate_display_fields("bad field, ok")
    assert err and "格式无效" in err
    _, err = validate_display_fields(", ".join(f"f{i}" for i in range(13)))
    assert err and "最多填写 12 个" in err


def test_extract_images_respects_configured_fields_and_supports_multiple_images():
    jpeg_b64 = base64.b64encode(_jpeg_bytes()).decode("ascii")
    png_uri = "data:image/png;base64," + base64.b64encode(PNG_1X1).decode("ascii")
    gif_b64 = base64.b64encode(b"GIF89a" + b"\x00" * 100).decode("ascii")
    body = json.dumps(
        {
            "event": "group.start",
            "screenshot": jpeg_b64,
            "extra": {"pic": png_uri},
            "ignored": gif_b64,
            "list_pics": [jpeg_b64, png_uri],
        }
    )

    # 配置多个图片字段：按字段顺序提取、支持 data URI 与裸 base64，未配置字段忽略
    images = extract_images(body, ["screenshot", "extra.pic"])
    assert [(x["field"], x["mime"]) for x in images] == [
        ("screenshot", "image/jpeg"),
        ("extra.pic", "image/png"),
    ]
    assert images[0]["bytes"] == _jpeg_bytes()
    assert images[1]["bytes"] == PNG_1X1

    # 单个字段是数组时一次提取多张图片
    listed = extract_images(body, ["list_pics"])
    assert [x["field"] for x in listed] == ["list_pics[0]", "list_pics[1]"]
    assert [x["mime"] for x in listed] == ["image/jpeg", "image/png"]

    # 留空保持旧行为：自动扫描整条消息
    assert len(extract_images(body)) == 5


def test_validate_image_fields():
    fields, err = validate_image_fields("screenshot, extra.pic，list_pics")
    assert err is None
    assert fields == ["screenshot", "extra.pic", "list_pics"]
    _, err = validate_image_fields("bad field/name")
    assert err and "图片字段" in err and "格式无效" in err
    _, err = validate_image_fields(", ".join(f"f{i}" for i in range(13)))
    assert err and "图片字段最多填写 12 个" in err


def test_extract_key_fields_supports_nested_paths_and_truncation():
    body = json.dumps(
        {"event": "group.start", "result": 0, "message": "已领取", "data": {"title": "每日奖励"}, "items": [{"name": "a"}]},
        ensure_ascii=False,
    )
    fields = ["event", "result", "message", "data.title", "items.0.name", "missing"]
    out = extract_key_fields(body, fields, max_len=160)
    assert [x["path"] for x in out] == ["event", "result", "message", "data.title", "items.0.name"]
    assert [x["value"] for x in out] == ["group.start", "0", "已领取", "每日奖励", "a"]

    long_body = json.dumps({"text": "x" * 300})
    truncated = extract_key_fields(long_body, ["text"], max_len=20)
    assert truncated[0]["value"].endswith("…")
    assert len(truncated[0]["value"]) == 21


def test_top_level_json_keys():
    assert top_level_json_keys('{"a":1,"b":{"c":2}}') == ["a", "b"]
    assert top_level_json_keys("[1,2]") == []
    assert top_level_json_keys("not json") == []