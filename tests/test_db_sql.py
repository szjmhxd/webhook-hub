from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime

from app.config import Settings
from app.db import Store, build_search_text, keyword_like_patterns


class CapturingCursor:
    def __init__(self, log):
        self.log = log
        self.rows = []

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        if "COUNT(*)" in sql:
            self.rows = [{"c": 1}]
        else:
            self.rows = [
                {
                    "id": 1,
                    "source": "bettergi",
                    "received_at": datetime.now(),
                    "method": "POST",
                    "content_type": "application/json",
                    "remote_ip": "192.168.1.20",
                    "summary": '{"event":"group.start"}',
                    "has_image": 1,
                    "kf_0": "group.start",
                }
            ]

    def fetchone(self):
        return self.rows[0]

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConnection:
    def __init__(self, log):
        self.log = log

    def cursor(self):
        return CapturingCursor(self.log)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


class FakePool:
    def __init__(self, log):
        self.log = log

    def connection(self):
        return FakeConnection(self.log)


def _store_with_capture(monkeypatch):
    log = []
    store = Store(Settings(mysql_password="x"))
    monkeypatch.setattr(store, "_get_pool", lambda: FakePool(log))
    return store, log


def _assert_pymysql_format_ok(sql: str, params):
    """模拟 pymysql 带参数执行时的 % 格式化：所有字面量 % 必须已转义为 %%。"""
    if params is None:
        return
    dummy = tuple("p" for _ in params)
    rendered = sql % dummy
    assert "%s" not in rendered
    return rendered


def test_list_messages_sql_survives_pymysql_percent_formatting(monkeypatch):
    store, log = _store_with_capture(monkeypatch)
    rows, total = store.list_messages(
        source="bettergi",
        keyword="已领取",
        fields_by_source={"bettergi": ["event", "message"]},
    )
    assert total == 1
    assert rows[0]["key_fields"] == [{"path": "event", "label": "event", "value": "group.start"}]
    assert rows[0]["has_image"] is True

    assert len(log) == 2
    for sql, params in log:
        rendered = _assert_pymysql_format_ok(sql, params)
        if rendered and "has_image" in rendered:
            # 转义后应还原成真正的 SQL LIKE 通配符
            assert "LIKE '%/9j/%'" in rendered
            assert "LIKE '%data:image/%'" in rendered


def test_list_messages_with_image_fields_sql_survives_percent_formatting(monkeypatch):
    store, log = _store_with_capture(monkeypatch)
    rows, total = store.list_messages(
        source="bettergi",
        image_fields_by_source={"bettergi": ["screenshot", "extra.pic"]},
    )
    assert total == 1
    assert rows[0]["image_items"] == []
    assert len(log) == 2
    for sql, params in log:
        rendered = _assert_pymysql_format_ok(sql, params)
        if rendered and "imt_0" in rendered:
            assert "JSON_TYPE" in rendered
            assert "JSON_LENGTH" in rendered


def test_keyword_like_patterns_match_plain_and_unicode_escaped_json():
    patterns = keyword_like_patterns("丘丘")
    assert "%丘丘%" in patterns
    # JSON 序列化后的 \u4e18 在 SQL LIKE 中要把反斜杠再转义一层，MySQL 才会按字面量匹配
    assert r"%\\u4e18\\u4e18%" in patterns
    # 兼容大写十六进制转义
    assert r"%\\u4E18\\u4E18%" in patterns
    # 纯 ASCII 不需要额外转义模式
    assert keyword_like_patterns("daily.reward") == ["%daily.reward%"]
    # 混合中英文时只转义非 ASCII 部分
    mixed = keyword_like_patterns("已领取OK")
    assert "%已领取OK%" in mixed
    assert r"%\\u5df2\\u9886\\u53d6OK%" in mixed
    # LIKE 通配符仍会被转义
    assert r"%100\%\_test%" in keyword_like_patterns("100%_test")


def test_build_search_text_decodes_unicode_and_redacts_images():
    import base64

    b64 = base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 120).decode("ascii")
    text = build_search_text(r'{"msg":"\u4e18\u4e18","screenshot":"' + b64 + '"}')
    assert "丘丘" in text
    assert r"\u4e18\u4e18" not in text
    assert b64[:80] not in text
    assert "已在上方展示" in text
    assert build_search_text("plain text") == "plain text"
    assert build_search_text("", "fallback") == "fallback"


def test_list_messages_keyword_filter_uses_search_text(monkeypatch):
    store, log = _store_with_capture(monkeypatch)
    rows, total = store.list_messages(keyword="丘丘")
    assert total == 1
    count_sql, count_params = log[0]
    # 只需一次 search_text LIKE，不再同时扫 text_content + LONGTEXT body 的多组转义模式
    assert "search_text LIKE %s" in count_sql and count_sql.count("LIKE") == 1
    assert any("丘丘" in str(p) for p in count_params)
    _assert_pymysql_format_ok(count_sql, count_params)
    for sql, params in log:
        _assert_pymysql_format_ok(sql, params)


def test_list_messages_full_sql_survives_pymysql_percent_formatting(monkeypatch):
    store, log = _store_with_capture(monkeypatch)
    store.list_messages_full(source="bettergi", keyword="a%b", limit=10)
    for sql, params in log:
        _assert_pymysql_format_ok(sql, params)


def test_list_messages_full_keyword_filter_uses_search_text(monkeypatch):
    store, log = _store_with_capture(monkeypatch)
    store.list_messages_full(keyword="丘丘", limit=10)
    sql, params = log[0]
    assert "search_text LIKE %s" in sql and sql.count("LIKE") == 1
    assert any("丘丘" in str(p) for p in params)
    _assert_pymysql_format_ok(sql, params)