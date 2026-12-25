"""MySQL 数据访问层（pymysql + DBUtils 连接池）。"""
from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

import pymysql
from dbutils.pooled_db import PooledDB
from pymysql.cursors import DictCursor

from .config import Settings
from .message_view import (
    MAX_IMAGES,
    clean_summary,
    compact_json_redacted,
    format_field_value,
    looks_like_image_head,
    split_display_fields,
)
from .timeutil import now_naive

log = logging.getLogger("webhook_hub.db")

SCHEMA_FILE = Path(__file__).resolve().parent.parent / "sql" / "schema.sql"

TITLE_FIELDS = (
    "title",
    "display_name",
    "enabled",
    "token_mode",
    "token",
    "token_in_path",
    "token_in_header",
    "ip_policy",
    "ip_list",
    "dynamic_rule",
    "retention_days",
    "read_token_mode",
    "read_token",
    "read_dynamic_rule",
    "display_fields",
    "image_fields",
    "signature_secret",
    "signature_window_seconds",
)


def build_search_text(body: str | None, text_content: str | None = None) -> str:
    """生成关键词检索用的规范化文本：解码 JSON Unicode 转义并省略内嵌图片 base64。

    避免搜索时扫描 LONGTEXT body 里的整段图片 base64；JSON 解析失败时退回原文。
    """
    raw = body or ""
    if not raw:
        return text_content or ""
    normalized = compact_json_redacted(raw)
    return normalized if normalized else (text_content or "")


def _like_contains(term: str) -> str:
    """构造 MySQL LIKE 包含匹配模式，并转义 \\、%、_ 通配符。"""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def keyword_like_patterns(keyword: str) -> list[str]:
    """关键词检索的 LIKE 模式：同时匹配原文和 JSON 里的 \\uXXXX 转义形式。

    BetterGI 等 .NET 来源的 JSON 会把中文序列化成 \\u4e18 这类转义，
    数据库里存的是原始 body，直接搜中文匹配不到，因此额外生成转义后的模式。
    """
    patterns: list[str] = []

    def add(term: str) -> None:
        pattern = _like_contains(term)
        if pattern not in patterns:
            patterns.append(pattern)

    add(keyword)
    try:
        escaped = json.dumps(keyword, ensure_ascii=True)[1:-1]
    except (TypeError, ValueError):
        return patterns
    if escaped != keyword:
        add(escaped)
        # 兼容大写十六进制的 \\uXXXX 转义（如 \\u4E18）
        upper = re.sub(r"\\u([0-9a-f]{4})", lambda m: "\\u" + m.group(1).upper(), escaped)
        if upper != escaped:
            add(upper)
    return patterns


def compute_cleanup_plan(
    title_rows: list[dict[str, Any]],
    global_days: int,
    now: datetime,
) -> tuple[list[tuple[str, datetime]], datetime, list[str]]:
    """按标题级保留设置计算清理计划。

    返回 (单独规则 [(来源, 截止时间)], 全局截止时间, 永久保留的来源列表)。
    retention_days 为 None 的来源走全局；0 永久保留；>0 单独计算。
    """
    custom: list[tuple[str, datetime]] = []
    permanent: list[str] = []
    for row in title_rows:
        days = row.get("retention_days")
        title = row.get("title")
        if not title or days is None:
            continue
        try:
            days_int = int(days)
        except (TypeError, ValueError):
            continue
        if days_int <= 0:
            permanent.append(title)
        else:
            custom.append((title, now - timedelta(days=days_int)))
    return custom, now - timedelta(days=global_days), permanent


def _parse_json_field(value: Any) -> Any:
    if isinstance(value, (str, bytes)) and value:
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return None
    return value


def _normalize_title(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """把数据库行转换成统一结构（布尔值、JSON 字段反序列化）。"""
    if row is None:
        return None
    item = dict(row)
    item["enabled"] = bool(item.get("enabled"))
    item["token_in_path"] = bool(item.get("token_in_path"))
    item["token_in_header"] = bool(item.get("token_in_header"))
    rule = item.get("dynamic_rule")
    item["dynamic_rule"] = _parse_json_field(rule) if rule is not None else None
    read_rule = item.get("read_dynamic_rule")
    item["read_dynamic_rule"] = _parse_json_field(read_rule) if read_rule is not None else None
    display_fields = _parse_json_field(item.get("display_fields"))
    if isinstance(display_fields, list):
        item["display_fields"] = [str(x) for x in display_fields if str(x).strip()]
    else:
        item["display_fields"] = []
    image_fields = _parse_json_field(item.get("image_fields"))
    if isinstance(image_fields, list):
        item["image_fields"] = [str(x) for x in image_fields if str(x).strip()]
    else:
        item["image_fields"] = []
    item["read_token_mode"] = item.get("read_token_mode") or "global"
    item["read_token"] = item.get("read_token") or None
    item["signature_secret"] = item.get("signature_secret") or None
    item["signature_enabled"] = bool(item.get("signature_secret"))
    try:
        item["signature_window_seconds"] = int(item.get("signature_window_seconds") or 300)
    except (TypeError, ValueError):
        item["signature_window_seconds"] = 300
    retention = item.get("retention_days")
    item["retention_days"] = int(retention) if retention is not None else None
    return item


def _normalize_notifiers(raw: Any) -> list[dict[str, Any]]:
    parsed = _parse_json_field(raw)
    if not isinstance(parsed, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in parsed:
        if not isinstance(item, dict):
            continue
        ctype = str(item.get("type") or "").strip()
        if not ctype or ctype in seen:
            continue
        config = item.get("config")
        if not isinstance(config, dict):
            config = {}
        seen.add(ctype)
        result.append({"type": ctype, "config": config})
    return result


def _normalize_task(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    item = dict(row)
    item["enabled"] = bool(item.get("enabled"))
    conditions = _parse_json_field(item.get("conditions"))
    item["conditions"] = [c for c in conditions if isinstance(c, dict)] if isinstance(conditions, list) else []
    item["notifiers"] = _normalize_notifiers(item.get("notifiers"))
    item["condition_logic"] = item.get("condition_logic") or "all"
    item["notify_when"] = item.get("notify_when") or "matched"
    item["scope_type"] = item.get("scope_type") or "today"
    item["day_start_hour"] = int(item.get("day_start_hour") if item.get("day_start_hour") is not None else 4)
    item["scope_hours"] = int(item.get("scope_hours") if item.get("scope_hours") is not None else 24)
    minutes = item.get("scope_minutes")
    item["scope_minutes"] = int(minutes) if minutes is not None else None
    return item


def _normalize_agent_api_key(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    item = dict(row)
    scopes = item.get("scopes")
    if isinstance(scopes, str):
        try:
            scopes = json.loads(scopes)
        except (ValueError, TypeError):
            scopes = []
    if not isinstance(scopes, list):
        scopes = []
    item["scopes"] = [str(s) for s in scopes if s]
    return item


class Store:
    """所有 MySQL 读写集中在这里，便于测试时用假实现替换。"""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._pool: PooledDB | None = None

    # ---------- 连接池 ----------
    def _get_pool(self) -> PooledDB:
        if self._pool is None:
            s = self.settings
            self._pool = PooledDB(
                creator=pymysql,
                mincached=1,
                maxcached=5,
                maxconnections=10,
                blocking=True,
                ping=1,  # 取连接时 ping，断线自动重连
                host=s.mysql_host,
                port=s.mysql_port,
                user=s.mysql_user,
                password=s.mysql_password,
                database=s.mysql_database,
                charset="utf8mb4",
                cursorclass=DictCursor,
                autocommit=False,
                connect_timeout=5,
                read_timeout=15,
                write_timeout=15,
            )
        return self._pool

    def close(self) -> None:
        if self._pool is not None:
            try:
                self._pool.close()
            finally:
                self._pool = None

    @contextmanager
    def _conn(self) -> Iterator[Any]:
        """取连接 → 执行 → 提交；异常回滚。池不可用（断线）时重置一次再试。"""
        try:
            pool = self._get_pool()
            conn = pool.connection()
        except Exception:
            # 池里的连接可能已全部失效，重置连接池后重试一次
            self.close()
            pool = self._get_pool()
            conn = pool.connection()
        try:
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                conn.close()
            except Exception:
                pass

    # ---------- 初始化 ----------
    def ensure_schema(self) -> None:
        raw = SCHEMA_FILE.read_text(encoding="utf-8")
        lines = [ln for ln in raw.splitlines() if not ln.strip().startswith("--")]
        statements = [s.strip() for s in "\n".join(lines).split(";") if s.strip()]
        with self._conn() as conn:
            with conn.cursor() as cur:
                for stmt in statements:
                    cur.execute(stmt)
                # 旧库升级：为已存在的 titles 表补 retention_days 列
                cur.execute("SHOW COLUMNS FROM titles LIKE 'retention_days'")
                if not cur.fetchone():
                    cur.execute(
                        "ALTER TABLE titles ADD COLUMN retention_days INT NULL DEFAULT NULL "
                        "COMMENT '消息保留天数：NULL=跟随全局 RETENTION_DAYS，0=永久保留，>0=单独天数' "
                        "AFTER dynamic_rule"
                    )
                # 旧库升级：补查询 API Token 的标题级配置列
                cur.execute("SHOW COLUMNS FROM titles LIKE 'read_token_mode'")
                if not cur.fetchone():
                    cur.execute(
                        "ALTER TABLE titles "
                        "ADD COLUMN read_token_mode ENUM('global','static','dynamic') NOT NULL DEFAULT 'global' "
                        "COMMENT '查询 API Token 模式：跟随全局/静态/动态' AFTER retention_days, "
                        "ADD COLUMN read_token VARCHAR(128) NULL COMMENT '静态查询 API Token' AFTER read_token_mode, "
                        "ADD COLUMN read_dynamic_rule JSON NULL COMMENT '动态查询 API Token 规则（结构同 dynamic_rule）' "
                        "AFTER read_token"
                    )
                # 旧库升级：补消息关键字段展示配置列
                cur.execute("SHOW COLUMNS FROM titles LIKE 'display_fields'")
                if not cur.fetchone():
                    cur.execute(
                        "ALTER TABLE titles ADD COLUMN display_fields JSON NULL "
                        "COMMENT '消息列表页突出展示的关键字段路径数组，如 [\"event\",\"result\"]' "
                        "AFTER read_dynamic_rule"
                    )
                # 旧库升级：补消息图片字段配置列（留空时自动扫描整条消息里的内嵌图片）
                cur.execute("SHOW COLUMNS FROM titles LIKE 'image_fields'")
                if not cur.fetchone():
                    cur.execute(
                        "ALTER TABLE titles ADD COLUMN image_fields JSON NULL "
                        "COMMENT '消息内嵌图片字段路径数组，如 [\"screenshot\",\"extra.pic\"]；留空自动扫描' "
                        "AFTER display_fields"
                    )
                # 旧库升级：补入站请求签名配置列（默认关闭，兼容无法自定义请求头的发送端）
                cur.execute("SHOW COLUMNS FROM titles LIKE 'signature_secret'")
                if not cur.fetchone():
                    cur.execute(
                        "ALTER TABLE titles ADD COLUMN signature_secret VARCHAR(255) NULL "
                        "COMMENT '可选：入站请求 HMAC 签名密钥，NULL=不启用' AFTER image_fields, "
                        "ADD COLUMN signature_window_seconds INT NOT NULL DEFAULT 300 "
                        "COMMENT '签名时间戳允许偏差秒数（30~3600）' AFTER signature_secret"
                    )
                # 旧库升级：补关键词检索专用列 search_text，并回填历史消息
                cur.execute("SHOW COLUMNS FROM messages LIKE 'search_text'")
                if not cur.fetchone():
                    cur.execute(
                        "ALTER TABLE messages ADD COLUMN search_text MEDIUMTEXT NULL "
                        "COMMENT '关键词检索文本：解码 JSON 转义、省略图片 base64' AFTER text_content"
                    )
                while True:
                    cur.execute(
                        "SELECT id, body FROM messages WHERE search_text IS NULL ORDER BY id LIMIT 500"
                    )
                    pending = cur.fetchall()
                    if not pending:
                        break
                    updates = [(build_search_text(row.get("body")), row["id"]) for row in pending]
                    cur.executemany("UPDATE messages SET search_text = %s WHERE id = %s", updates)
                # 旧库升级：定时任务通知渠道从全局表迁移为每条任务自带 notifiers
                cur.execute("SHOW COLUMNS FROM session_tasks LIKE 'notifiers'")
                if not cur.fetchone():
                    cur.execute(
                        "ALTER TABLE session_tasks ADD COLUMN notifiers JSON NULL "
                        "COMMENT '任务单独的通知渠道配置：[{type, config}]'"
                    )
                # 旧库升级：定时任务支持「最近 N 分钟」窗口（心跳/静默监控）
                cur.execute("SHOW COLUMNS FROM session_tasks LIKE 'scope_minutes'")
                if not cur.fetchone():
                    cur.execute(
                        "ALTER TABLE session_tasks "
                        "MODIFY COLUMN scope_type ENUM('today','recent','recent_min','all') "
                        "NOT NULL DEFAULT 'today' COMMENT '查询时间范围', "
                        "ADD COLUMN scope_minutes INT NULL COMMENT 'recent_min 模式回溯分钟数' "
                        "AFTER scope_hours"
                    )
                cur.execute("SHOW TABLES LIKE 'notify_channels'")
                if cur.fetchone():
                    cur.execute("SELECT id, type, config FROM notify_channels")
                    channel_map: dict[int, dict[str, Any]] = {}
                    for ch in cur.fetchall():
                        cfg = _parse_json_field(ch.get("config"))
                        channel_map[int(ch["id"])] = {
                            "type": ch.get("type") or "",
                            "config": cfg if isinstance(cfg, dict) else {},
                        }
                    cur.execute(
                        "SELECT id, channel_ids, notifiers FROM session_tasks "
                        "WHERE channel_ids IS NOT NULL AND channel_ids <> '[]'"
                    )
                    for task_row in cur.fetchall():
                        if _normalize_notifiers(task_row.get("notifiers")):
                            continue
                        raw_ids = _parse_json_field(task_row.get("channel_ids"))
                        if not isinstance(raw_ids, list):
                            continue
                        migrated = []
                        for cid in raw_ids:
                            try:
                                item = channel_map.get(int(cid))
                            except (TypeError, ValueError):
                                item = None
                            if item and item.get("type"):
                                migrated.append(item)
                        if migrated:
                            cur.execute(
                                "UPDATE session_tasks SET notifiers = %s WHERE id = %s",
                                (json.dumps(migrated, ensure_ascii=False), task_row["id"]),
                            )

    # ---------- 标题（titles） ----------
    def list_titles(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM titles ORDER BY id ASC")
                return [_normalize_title(r) for r in cur.fetchall()]  # type: ignore[misc]

    def get_title(self, title: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM titles WHERE title = %s", (title,))
                return _normalize_title(cur.fetchone())

    def get_title_by_id(self, title_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM titles WHERE id = %s", (title_id,))
                return _normalize_title(cur.fetchone())

    def create_title(self, data: dict[str, Any]) -> int:
        now = now_naive()
        rule = data.get("dynamic_rule")
        rule_json = json.dumps(rule, ensure_ascii=False) if rule else None
        read_rule = data.get("read_dynamic_rule")
        read_rule_json = json.dumps(read_rule, ensure_ascii=False) if read_rule else None
        fields = data.get("display_fields") or []
        if isinstance(fields, str):
            fields = _parse_json_field(fields) or []
        fields_json = json.dumps(fields, ensure_ascii=False) if fields else None
        image_fields = data.get("image_fields") or []
        if isinstance(image_fields, str):
            image_fields = _parse_json_field(image_fields) or []
        image_fields_json = json.dumps(image_fields, ensure_ascii=False) if image_fields else None
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO titles
                      (title, display_name, enabled, token_mode, token,
                       token_in_path, token_in_header, ip_policy, ip_list, dynamic_rule,
                       retention_days, read_token_mode, read_token, read_dynamic_rule, display_fields,
                       image_fields, signature_secret, signature_window_seconds, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        data["title"],
                        data.get("display_name") or None,
                        int(bool(data.get("enabled", True))),
                        data.get("token_mode", "static"),
                        data.get("token") or None,
                        int(bool(data.get("token_in_path", True))),
                        int(bool(data.get("token_in_header", False))),
                        data.get("ip_policy", "none"),
                        data.get("ip_list") or None,
                        rule_json,
                        data.get("retention_days"),
                        data.get("read_token_mode") or "global",
                        data.get("read_token") or None,
                        read_rule_json,
                        fields_json,
                        image_fields_json,
                        data.get("signature_secret") or None,
                        int(data.get("signature_window_seconds") or 300),
                        now,
                        now,
                    ),
                )
                return int(cur.lastrowid)

    def update_title(self, title_id: int, data: dict[str, Any]) -> None:
        now = now_naive()
        rule = data.get("dynamic_rule")
        rule_json = json.dumps(rule, ensure_ascii=False) if rule else None
        read_rule = data.get("read_dynamic_rule")
        read_rule_json = json.dumps(read_rule, ensure_ascii=False) if read_rule else None
        fields = data.get("display_fields") or []
        if isinstance(fields, str):
            fields = _parse_json_field(fields) or []
        fields_json = json.dumps(fields, ensure_ascii=False) if fields else None
        image_fields = data.get("image_fields") or []
        if isinstance(image_fields, str):
            image_fields = _parse_json_field(image_fields) or []
        image_fields_json = json.dumps(image_fields, ensure_ascii=False) if image_fields else None
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE titles SET
                      title = %s, display_name = %s, enabled = %s, token_mode = %s, token = %s,
                      token_in_path = %s, token_in_header = %s, ip_policy = %s, ip_list = %s,
                      dynamic_rule = %s, retention_days = %s,
                      read_token_mode = %s, read_token = %s, read_dynamic_rule = %s,
                      display_fields = %s, image_fields = %s,
                      signature_secret = %s, signature_window_seconds = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    (
                        data["title"],
                        data.get("display_name") or None,
                        int(bool(data.get("enabled", True))),
                        data.get("token_mode", "static"),
                        data.get("token") or None,
                        int(bool(data.get("token_in_path", True))),
                        int(bool(data.get("token_in_header", False))),
                        data.get("ip_policy", "none"),
                        data.get("ip_list") or None,
                        rule_json,
                        data.get("retention_days"),
                        data.get("read_token_mode") or "global",
                        data.get("read_token") or None,
                        read_rule_json,
                        fields_json,
                        image_fields_json,
                        data.get("signature_secret") or None,
                        int(data.get("signature_window_seconds") or 300),
                        now,
                        title_id,
                    ),
                )

    def delete_title(self, title_id: int) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM task_run_logs WHERE task_id IN "
                    "(SELECT id FROM session_tasks WHERE title = (SELECT title FROM titles WHERE id = %s))",
                    (title_id,),
                )
                cur.execute(
                    "DELETE FROM session_tasks WHERE title = (SELECT title FROM titles WHERE id = %s)",
                    (title_id,),
                )
                cur.execute("DELETE FROM titles WHERE id = %s", (title_id,))

    # ---------- 会话定时任务（session_tasks） ----------
    def list_tasks(self, title: str | None = None, enabled_only: bool = False) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if title:
            where.append("title = %s")
            params.append(title)
        if enabled_only:
            where.append("enabled = 1")
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM session_tasks {clause} ORDER BY id ASC", params)
                return [_normalize_task(r) for r in cur.fetchall()]  # type: ignore[misc]

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM session_tasks WHERE id = %s", (task_id,))
                return _normalize_task(cur.fetchone())

    def create_task(self, data: dict[str, Any]) -> int:
        now = now_naive()
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO session_tasks
                      (title, name, enabled, cron_expr, scope_type, day_start_hour, scope_hours,
                       scope_minutes, condition_logic, conditions, notify_when, notifiers,
                       created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        data["title"],
                        data["name"],
                        int(bool(data.get("enabled", True))),
                        data.get("cron_expr") or "",
                        data.get("scope_type") or "today",
                        int(data.get("day_start_hour") if data.get("day_start_hour") is not None else 4),
                        int(data.get("scope_hours") or 24),
                        int(data["scope_minutes"]) if data.get("scope_minutes") else None,
                        data.get("condition_logic") or "all",
                        json.dumps(data.get("conditions") or [], ensure_ascii=False),
                        data.get("notify_when") or "matched",
                        json.dumps(data.get("notifiers") or [], ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                return int(cur.lastrowid)

    def update_task(self, task_id: int, data: dict[str, Any]) -> None:
        now = now_naive()
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE session_tasks SET
                      title = %s, name = %s, enabled = %s, cron_expr = %s,
                      scope_type = %s, day_start_hour = %s, scope_hours = %s,
                      scope_minutes = %s,
                      condition_logic = %s, conditions = %s, notify_when = %s,
                      notifiers = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    (
                        data["title"],
                        data["name"],
                        int(bool(data.get("enabled", True))),
                        data.get("cron_expr") or "",
                        data.get("scope_type") or "today",
                        int(data.get("day_start_hour") if data.get("day_start_hour") is not None else 4),
                        int(data.get("scope_hours") or 24),
                        int(data["scope_minutes"]) if data.get("scope_minutes") else None,
                        data.get("condition_logic") or "all",
                        json.dumps(data.get("conditions") or [], ensure_ascii=False),
                        data.get("notify_when") or "matched",
                        json.dumps(data.get("notifiers") or [], ensure_ascii=False),
                        now,
                        task_id,
                    ),
                )

    def delete_task(self, task_id: int) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM task_run_logs WHERE task_id = %s", (task_id,))
                cur.execute("DELETE FROM session_tasks WHERE id = %s", (task_id,))

    def record_task_run(
        self,
        task_id: int,
        *,
        ran_at: datetime,
        status: str,
        message: str,
        title: str = "",
        task_name: str = "",
        trigger: str = "schedule",
    ) -> None:
        now = now_naive()
        trigger_type = "manual" if trigger == "manual" else "schedule"
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE session_tasks
                    SET last_run_at = %s, last_status = %s, last_message = %s
                    WHERE id = %s
                    """,
                    (ran_at, status[:16], (message or "")[:4000], task_id),
                )
                cur.execute(
                    """
                    INSERT INTO task_run_logs
                      (task_id, title, task_name, ran_at, trigger_type, status, message, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        task_id,
                        (title or "")[:64],
                        (task_name or "")[:80],
                        ran_at,
                        trigger_type,
                        status[:16],
                        (message or "")[:4000],
                        now,
                    ),
                )
                # 每个任务只保留最近 300 条运行日志，避免长期运行无限增长
                cur.execute(
                    """
                    DELETE FROM task_run_logs
                    WHERE task_id = %s AND id NOT IN (
                      SELECT id FROM (
                        SELECT id FROM task_run_logs WHERE task_id = %s
                        ORDER BY ran_at DESC, id DESC LIMIT 300
                      ) AS keep_rows
                    )
                    """,
                    (task_id, task_id),
                )

    def list_task_run_logs(
        self,
        task_id: int,
        *,
        status: str | None = None,
        page: int = 1,
        per_page: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        where = ["task_id = %s"]
        params: list[Any] = [task_id]
        if status:
            where.append("status = %s")
            params.append(status)
        clause = "WHERE " + " AND ".join(where)
        offset = max(page - 1, 0) * per_page
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) AS c FROM task_run_logs {clause}", params)
                total = int(cur.fetchone()["c"])
                cur.execute(
                    f"""
                    SELECT id, task_id, title, task_name, ran_at, trigger_type, status, message
                    FROM task_run_logs {clause}
                    ORDER BY ran_at DESC, id DESC
                    LIMIT %s OFFSET %s
                    """,
                    [*params, per_page, offset],
                )
                return list(cur.fetchall()), total

    # ---------- 消息（messages） ----------
    def insert_message(
        self,
        *,
        source: str,
        received_at: datetime,
        method: str,
        content_type: str | None,
        remote_ip: str | None,
        body: str,
        text_content: str | None,
    ) -> int:
        search_text = build_search_text(body, text_content)
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO messages
                      (source, received_at, method, content_type, remote_ip, body, text_content, search_text)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (source, received_at, method, content_type, remote_ip, body, text_content, search_text),
                )
                return int(cur.lastrowid)

    def list_messages(
        self,
        *,
        source: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        keyword: str | None = None,
        page: int = 1,
        per_page: int = 20,
        fields_by_source: dict[str, list[str]] | None = None,
        image_fields_by_source: dict[str, list[str]] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = []
        params: list[Any] = []
        if source:
            where.append("source = %s")
            params.append(source)
        if since is not None:
            where.append("received_at >= %s")
            params.append(since)
        if until is not None:
            where.append("received_at <= %s")
            params.append(until)
        if keyword:
            # search_text 已解码 \uXXXX 并省略图片 base64，这里只需一次 LIKE；
            # 历史数据在 ensure_schema 启动时回填。
            where.append("search_text LIKE %s")
            params.append(_like_contains(keyword))
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        offset = max(page - 1, 0) * per_page

        # 本页需要展示的关键字段：把各会话配置的字段路径合并去重，交给 MySQL JSON_EXTRACT 取值，
        # 避免把整段 body（可能含大段图片 base64）拉回应用层。
        field_paths: list[str] = []
        fields_norm: dict[str, list[str]] = {}
        for src, raw_fields in (fields_by_source or {}).items():
            clean = split_display_fields(raw_fields)
            if clean:
                fields_norm[src] = clean
                for path in clean:
                    if path not in field_paths:
                        field_paths.append(path)
        field_paths = field_paths[:24]
        field_index = {path: idx for idx, path in enumerate(field_paths)}

        # 本页需要展示的图片字段：只取 JSON 类型、长度和前 96 字判断是否有图片，避免把整段图片拉回。
        image_fields_norm: dict[str, list[str]] = {}
        image_paths: list[str] = []
        for src, raw_fields in (image_fields_by_source or {}).items():
            clean = split_display_fields(raw_fields)
            if clean:
                image_fields_norm[src] = clean
                for path in clean:
                    if path not in image_paths:
                        image_paths.append(path)
        image_paths = image_paths[:24]
        image_index = {path: idx for idx, path in enumerate(image_paths)}

        select_parts = [
            "id, source, received_at, method, content_type, remote_ip",
            "LEFT(COALESCE(text_content, body), 200) AS summary",
            # 注意：pymysql 在带参数执行时会对整条 SQL 做 % 格式化，字面量 % 必须写成 %%
            "(body LIKE '%%/9j/%%' OR body LIKE '%%iVBORw0KGgo%%' OR body LIKE '%%R0lGOD%%' "
            "OR body LIKE '%%UklGR%%' OR body LIKE '%%data:image/%%') AS has_image",
        ]
        select_params: list[Any] = []
        for idx, path in enumerate(field_paths):
            json_path = "$." + ".".join('"' + seg.replace('"', '\\"') + '"' for seg in path.split("."))
            select_parts.append(
                "JSON_UNQUOTE(JSON_EXTRACT(CASE WHEN JSON_VALID(body) THEN body ELSE '{}' END, %s)) "
                f"AS kf_{idx}"
            )
            select_params.append(json_path)
        for idx, path in enumerate(image_paths):
            json_path = "$." + ".".join('"' + seg.replace('"', '\\"') + '"' for seg in path.split("."))
            expr = "JSON_EXTRACT(CASE WHEN JSON_VALID(body) THEN body ELSE '{}' END, %s)"
            select_parts.append(f"JSON_TYPE({expr}) AS imt_{idx}")
            select_parts.append(f"JSON_LENGTH({expr}) AS iml_{idx}")
            select_parts.append(f"LEFT(JSON_UNQUOTE({expr}), 96) AS imh_{idx}")
            select_params.extend([json_path, json_path, json_path])

        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) AS c FROM messages {clause}", params)
                total = int(cur.fetchone()["c"])
                cur.execute(
                    f"""
                    SELECT {", ".join(select_parts)}
                    FROM messages {clause}
                    ORDER BY received_at DESC, id DESC
                    LIMIT %s OFFSET %s
                    """,
                    [*select_params, *params, per_page, offset],
                )
                rows = list(cur.fetchall())

        for row in rows:
            row["has_image"] = bool(row.get("has_image"))
            row["summary"] = clean_summary(row.get("summary"))
            key_fields: list[dict] = []
            for path in fields_norm.get(row.get("source") or "", []):
                idx = field_index.get(path)
                if idx is None:
                    continue
                raw_value = row.get(f"kf_{idx}")
                if raw_value is None or raw_value == "null":
                    continue
                text = format_field_value(str(raw_value), max_len=160)
                if text:
                    key_fields.append({"path": path, "label": path, "value": text})
            row["key_fields"] = key_fields

            src = row.get("source") or ""
            image_items: list[dict[str, Any]] = []
            if src in image_fields_norm:
                # 已配置图片字段：只展示这些字段里的图片，多个字段按顺序一起显示。
                count = 0
                for path in image_fields_norm[src]:
                    idx = image_index.get(path)
                    if idx is None:
                        continue
                    jtype = row.get(f"imt_{idx}")
                    if jtype == "STRING":
                        head = str(row.get(f"imh_{idx}") or "")
                        if looks_like_image_head(head):
                            if count < MAX_IMAGES:
                                image_items.append({"index": count, "field": path})
                            count += 1
                    elif jtype == "ARRAY":
                        try:
                            length = int(row.get(f"iml_{idx}") or 0)
                        except (TypeError, ValueError):
                            length = 0
                        head = str(row.get(f"imh_{idx}") or "").lstrip()
                        first = head[1:].lstrip() if head.startswith("[") else head
                        if first.startswith(("'", '"')):
                            first = first[1:].lstrip()
                        if length <= 0 or not looks_like_image_head(first):
                            continue
                        for arr_idx in range(length):
                            if count >= MAX_IMAGES:
                                break
                            image_items.append({"index": count, "field": f"{path}[{arr_idx}]"})
                            count += 1
                row["has_image"] = bool(image_items)
            elif row["has_image"] and image_items == []:
                # 未配置图片字段：保持旧行为，自动检测到图片时显示第一张缩略图。
                image_items = [{"index": 0, "field": ""}]
            row["image_items"] = image_items
        return rows, total

    def list_messages_full(
        self,
        *,
        source: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        keyword: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """只读查询 API 使用：返回完整字段（含 body），按接收时间倒序。"""
        where: list[str] = []
        params: list[Any] = []
        if source:
            where.append("source = %s")
            params.append(source)
        if since is not None:
            where.append("received_at >= %s")
            params.append(since)
        if until is not None:
            where.append("received_at <= %s")
            params.append(until)
        if keyword:
            where.append("search_text LIKE %s")
            params.append(_like_contains(keyword))
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT id, source, received_at, method, content_type, remote_ip, body, text_content
                    FROM messages {clause}
                    ORDER BY received_at DESC, id DESC
                    LIMIT %s
                    """,
                    [*params, limit],
                )
                return list(cur.fetchall())

    def get_message(self, message_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM messages WHERE id = %s", (message_id,))
                return cur.fetchone()

    def delete_message(self, message_id: int) -> int:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM messages WHERE id = %s", (message_id,))
                return int(cur.rowcount)

    def delete_messages_before(self, cutoff: datetime) -> int:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM messages WHERE received_at < %s", (cutoff,))
                return int(cur.rowcount)

    def cleanup_expired(self, retention_days: int, now: datetime | None = None) -> int:
        """按全局 + 标题级保留规则清理过期消息，返回删除条数。

        - 标题 retention_days 为 NULL：跟随全局 retention_days
        - 标题 retention_days = 0：永久保留，不清理
        - 标题 retention_days > 0：按该标题单独的天数清理
        - 找不到对应标题的消息（如标题已删除）：按全局 retention_days 清理
        """
        base_now = now or now_naive()
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT title, retention_days FROM titles")
                title_rows = list(cur.fetchall())
                custom, global_cutoff, permanent = compute_cleanup_plan(title_rows, retention_days, base_now)
                deleted = 0
                for source, cutoff in custom:
                    cur.execute(
                        "DELETE FROM messages WHERE source = %s AND received_at < %s",
                        (source, cutoff),
                    )
                    deleted += int(cur.rowcount)
                # 有单独规则或永久保留的来源不参与全局清理
                protected = [source for source, _ in custom] + permanent
                if protected:
                    placeholders = ", ".join(["%s"] * len(protected))
                    cur.execute(
                        f"DELETE FROM messages WHERE source NOT IN ({placeholders}) AND received_at < %s",
                        [*protected, global_cutoff],
                    )
                else:
                    cur.execute("DELETE FROM messages WHERE received_at < %s", (global_cutoff,))
                deleted += int(cur.rowcount)
                return deleted

    def ping(self) -> bool:
        try:
            with self._conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 AS ok")
                    cur.fetchone()
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("数据库连接检查失败: %s", exc)
            return False

    # ---------- 应用配置（app_settings） ----------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT setting_value FROM app_settings WHERE setting_key = %s",
                    (key,),
                )
                row = cur.fetchone()
                if not row:
                    return default
                return row.get("setting_value")

    def set_setting(self, key: str, value: str, updated_by: str | None = None) -> None:
        now = now_naive()
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO app_settings
                      (setting_key, setting_value, updated_at, updated_by, created_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                      setting_value = VALUES(setting_value),
                      updated_at = VALUES(updated_at),
                      updated_by = VALUES(updated_by)
                    """,
                    (key, value, now, updated_by, now),
                )

    # ---------- Agent 临时接入密钥（agent_api_keys） ----------
    def create_agent_api_key(
        self,
        *,
        name: str,
        key_prefix: str,
        key_hash: str,
        scopes: list[str],
        expires_at: datetime,
        created_by: str | None = None,
    ) -> int:
        now = now_naive()
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO agent_api_keys
                      (name, key_prefix, key_hash, scopes, expires_at, created_at, created_by)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        name,
                        key_prefix,
                        key_hash,
                        json.dumps(list(scopes), ensure_ascii=False),
                        expires_at,
                        now,
                        created_by,
                    ),
                )
                return int(cur.lastrowid)

    def list_agent_api_keys(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM agent_api_keys ORDER BY id DESC")
                return [_normalize_agent_api_key(r) for r in cur.fetchall()]  # type: ignore[misc]

    def get_agent_api_key_by_hash(self, key_hash: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM agent_api_keys WHERE key_hash = %s", (key_hash,))
                return _normalize_agent_api_key(cur.fetchone())

    def touch_agent_api_key(self, key_id: int, used_at: datetime, ip: str | None = None) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE agent_api_keys SET last_used_at = %s, last_used_ip = %s WHERE id = %s",
                    (used_at, ip, key_id),
                )

    def revoke_agent_api_key(self, key_id: int) -> bool:
        now = now_naive()
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE agent_api_keys SET revoked_at = %s WHERE id = %s AND revoked_at IS NULL",
                    (now, key_id),
                )
                return cur.rowcount > 0