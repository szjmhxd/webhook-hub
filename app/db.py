"""MySQL 数据访问层（pymysql + DBUtils 连接池）。"""
from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

import pymysql
from dbutils.pooled_db import PooledDB
from pymysql.cursors import DictCursor

from .config import Settings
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
)


def _normalize_title(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """把数据库行转换成统一结构（布尔值、JSON 字段反序列化）。"""
    if row is None:
        return None
    item = dict(row)
    item["enabled"] = bool(item.get("enabled"))
    item["token_in_path"] = bool(item.get("token_in_path"))
    item["token_in_header"] = bool(item.get("token_in_header"))
    rule = item.get("dynamic_rule")
    if isinstance(rule, (str, bytes)) and rule:
        try:
            item["dynamic_rule"] = json.loads(rule)
        except (ValueError, TypeError):
            item["dynamic_rule"] = None
    elif rule is None:
        item["dynamic_rule"] = None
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
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO titles
                      (title, display_name, enabled, token_mode, token,
                       token_in_path, token_in_header, ip_policy, ip_list, dynamic_rule,
                       created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
                        now,
                        now,
                    ),
                )
                return int(cur.lastrowid)

    def update_title(self, title_id: int, data: dict[str, Any]) -> None:
        now = now_naive()
        rule = data.get("dynamic_rule")
        rule_json = json.dumps(rule, ensure_ascii=False) if rule else None
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE titles SET
                      title = %s, display_name = %s, enabled = %s, token_mode = %s, token = %s,
                      token_in_path = %s, token_in_header = %s, ip_policy = %s, ip_list = %s,
                      dynamic_rule = %s, updated_at = %s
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
                        now,
                        title_id,
                    ),
                )

    def delete_title(self, title_id: int) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM titles WHERE id = %s", (title_id,))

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
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO messages
                      (source, received_at, method, content_type, remote_ip, body, text_content)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (source, received_at, method, content_type, remote_ip, body, text_content),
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
            kw = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("(text_content LIKE %s OR body LIKE %s)")
            params.extend([f"%{kw}%", f"%{kw}%"])
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        offset = max(page - 1, 0) * per_page

        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) AS c FROM messages {clause}", params)
                total = int(cur.fetchone()["c"])
                cur.execute(
                    f"""
                    SELECT id, source, received_at, method, content_type, remote_ip,
                           LEFT(COALESCE(text_content, body), 200) AS summary
                    FROM messages {clause}
                    ORDER BY received_at DESC, id DESC
                    LIMIT %s OFFSET %s
                    """,
                    [*params, per_page, offset],
                )
                rows = list(cur.fetchall())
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
            kw = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("(text_content LIKE %s OR body LIKE %s)")
            params.extend([f"%{kw}%", f"%{kw}%"])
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
        from datetime import timedelta

        cutoff = (now or datetime.now()) - timedelta(days=retention_days)
        return self.delete_messages_before(cutoff)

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