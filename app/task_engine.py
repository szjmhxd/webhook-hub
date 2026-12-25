"""会话定时任务：cron 调度、消息条件判断与多渠道通知。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import smtplib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from typing import Any

from .message_view import clean_summary, extract_key_fields
from .timeutil import now_naive

log = logging.getLogger("webhook_hub.tasks")

CHANNEL_TYPES = {
    "webhook": "Webhook",
    "websocket": "WebSocket",
    "email": "邮箱",
    "mail_gateway": "邮件网关",
    "feishu": "飞书机器人",
    "wecom": "企业微信机器人",
    "dingtalk": "钉钉机器人",
    "bark": "Bark",
    "serverchan": "Server酱",
    "gotify": "Gotify",
    "ntfy": "ntfy",
    "pushplus": "PushPlus",
    "xxtui": "XXTUI",
    "telegram": "Telegram",
    "discord": "Discord",
    "onebot": "OneBot",
}
XXTUI_CHANNELS = {
    "": "默认（WX_MP 微信公众号）",
    "WX_MP": "WX_MP · 微信公众号",
    "WX_QY_ROBOT": "WX_QY_ROBOT · 企业微信消息推送",
    "DING_ROBOT": "DING_ROBOT · 钉钉群机器人",
    "FEI_SHU_ROBOT": "FEI_SHU_ROBOT · 飞书群机器人",
    "BARK": "BARK · Bark",
    "EMAIL": "EMAIL · 电子邮箱",
    "SMS_VOICE": "SMS_VOICE · 短信/语音电话",
    "CMCC_NEWMSG": "CMCC_NEWMSG · 中国移动新消息",
    "CUSTOM_HTTP": "CUSTOM_HTTP · 自定义接口",
}
XXTUI_DEFAULT_BASE = "https://www.xxtui.com"
# 飞牛「邮件网关」中转站：docker-compose 里已配 host.docker.internal:host-gateway，容器内可直接访问宿主机 18765
MAIL_GATEWAY_DEFAULT_BASE = "http://host.docker.internal:18765"
CONDITION_TYPES = {
    "keyword": "内容包含",
    "field_equals": "JSON 字段等于",
    "field_contains": "JSON 字段包含",
}
SCOPE_TYPES = {
    "today": "今日业务日界起",
    "recent": "最近 N 小时",
    "recent_min": "最近 N 分钟",
    "all": "全部历史",
}
NOTIFY_WHEN = {
    "matched": "符合条件时通知",
    "unmatched": "不符合条件时通知",
}
TASK_STATUS_LABELS = {
    "notified": "已通知",
    "skipped": "无需通知",
    "partial": "部分通知",
    "failed": "通知失败",
}
TASK_TRIGGER_LABELS = {
    "schedule": "定时触发",
    "manual": "手动运行",
}

_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


def decode_unicode_escapes(text: str | None) -> str:
    """把 JSON 里的 \\uXXXX 转义还原成字符，兼容 BetterGI 等发送端中文转义。"""
    if not text or "\\u" not in text:
        return text or ""
    return _UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)


def split_cron_lines(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [line.strip() for line in raw.replace("\r", "\n").split("\n") if line.strip()]


def validate_cron_expr(raw: str | None) -> tuple[bool, list[str]]:
    from croniter import croniter

    lines = split_cron_lines(raw)
    if not lines:
        return False, ["请至少填写一条 cron 表达式。"]
    errors: list[str] = []
    for idx, line in enumerate(lines, start=1):
        if not croniter.is_valid(line):
            errors.append(f"第 {idx} 条 cron 表达式无效：{line}（标准 5 段格式，例如 0 11 * * *）")
    return (not errors), errors


_WEEKDAY_NAMES = {
    "0": "周日",
    "1": "周一",
    "2": "周二",
    "3": "周三",
    "4": "周四",
    "5": "周五",
    "6": "周六",
    "7": "周日",
}


def _describe_weekday_field(field: str) -> str | None:
    """把星期字段翻成中文，复杂表达式返回 None 走通用描述。"""
    if field == "*":
        return ""
    if field == "1-5":
        return "工作日"
    if field in _WEEKDAY_NAMES:
        return f"每{_WEEKDAY_NAMES[field]}"
    if "," in field:
        names: list[str] = []
        for part in field.split(","):
            part = part.strip()
            if part not in _WEEKDAY_NAMES:
                return None
            name = _WEEKDAY_NAMES[part].replace("周", "")
            if name not in names:
                names.append(name)
        return "每周" + "、".join(names)
    return None


def describe_cron_line(line: str) -> str:
    """把单条标准 5 段 cron 表达式解释为中文。"""
    parts = line.split()
    if len(parts) != 5:
        return f"无法解析：{line}"
    minute, hour, dom, mon, dow = parts
    minute_step = re.fullmatch(r"\*/(\d+)", minute)
    hour_step = re.fullmatch(r"\*/(\d+)", hour)
    if minute == "*" and hour == "*" and dom == "*" and mon == "*" and dow == "*":
        return "每分钟运行一次"
    if minute_step and hour == "*" and dom == "*" and mon == "*" and dow == "*":
        step = int(minute_step.group(1))
        return f"每 {step} 分钟运行一次" if step > 1 else "每分钟运行一次"
    if minute.isdigit() and hour == "*" and dom == "*" and mon == "*" and dow == "*":
        return f"每小时的第 {int(minute)} 分钟运行"
    if minute.isdigit() and hour_step and dom == "*" and mon == "*" and dow == "*":
        step = int(hour_step.group(1))
        return f"每 {step} 小时的第 {int(minute)} 分钟运行（从 0 点起）"
    if minute.isdigit() and hour.isdigit():
        hhmm = f"{int(hour):02d}:{int(minute):02d}"
        if mon == "*" and dom == "*":
            weekday = _describe_weekday_field(dow)
            if weekday is not None:
                if weekday == "":
                    return f"每天 {hhmm} 运行"
                if weekday == "工作日":
                    return f"工作日 {hhmm} 运行"
                return f"{weekday} {hhmm} 运行"
        if mon == "*" and dow == "*" and dom.isdigit():
            return f"每月 {int(dom)} 日 {hhmm} 运行"
    if minute.isdigit() and all(h.isdigit() for h in hour.split(",")):
        times = "、".join(f"{int(h):02d}:{int(minute):02d}" for h in hour.split(","))
        if dom == "*" and mon == "*" and dow == "*":
            return f"每天 {times} 运行"
    return f"分 {minute} · 时 {hour} · 日 {dom} · 月 {mon} · 周 {dow}（标准 5 段 cron，北京时间）"


def describe_cron_lines(cron_expr: str | None) -> list[dict[str, str]]:
    """逐行解释 cron，返回 [{expr, text}]。"""
    result: list[dict[str, str]] = []
    for line in split_cron_lines(cron_expr):
        result.append({"expr": line, "text": describe_cron_line(line)})
    return result


def next_run_times(cron_expr: str | None, count: int = 5, now: datetime | None = None) -> list[datetime]:
    """计算接下来 count 次运行时间（合并多行 cron，去重并升序排列）。"""
    from croniter import croniter

    base = (now or now_naive()).replace(second=0, microsecond=0)
    candidates: set[datetime] = set()
    for line in split_cron_lines(cron_expr):
        try:
            if not croniter.is_valid(line):
                continue
            it = croniter(line, base)
            for _ in range(max(1, count)):
                nxt = it.get_next(datetime)
                candidates.add(nxt.replace(second=0, microsecond=0))
        except Exception:  # noqa: BLE001
            continue
    return sorted(candidates)[: max(1, count)]


def describe_relative_time(target: datetime, now: datetime | None = None) -> str:
    """把未来时间转换成“约 X 分钟后 / X 小时后 / X 天后”。"""
    base = now or now_naive()
    seconds = int((target - base).total_seconds())
    if seconds <= 0:
        return "即将运行"
    if seconds < 60:
        return "不到 1 分钟后"
    minutes = seconds // 60
    if minutes < 60:
        return f"约 {minutes} 分钟后"
    hours = minutes // 60
    remain_minutes = minutes % 60
    if hours < 24:
        if remain_minutes:
            return f"约 {hours} 小时 {remain_minutes} 分钟后"
        return f"约 {hours} 小时后"
    days = hours // 24
    remain_hours = hours % 24
    if remain_hours:
        return f"约 {days} 天 {remain_hours} 小时后"
    return f"约 {days} 天后"


def humanize_duration(delta: timedelta) -> str:
    seconds = max(0, int(delta.total_seconds()))
    if seconds < 60:
        return f"{seconds} 秒"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} 分钟"
    hours = minutes // 60
    remain_minutes = minutes % 60
    if hours < 24:
        return f"{hours} 小时 {remain_minutes} 分钟" if remain_minutes else f"{hours} 小时"
    days = hours // 24
    remain_hours = hours % 24
    return f"{days} 天 {remain_hours} 小时" if remain_hours else f"{days} 天"


def describe_conditions(task: dict[str, Any]) -> str:
    conditions = task.get("conditions") or []
    logic = task.get("condition_logic") or "all"
    if not conditions:
        cond_text = "任意消息"
    else:
        joiner = " 且 " if logic == "all" else " 或 "
        parts = []
        for cond in conditions:
            ctype = cond.get("type") or "keyword"
            value = str(cond.get("value") or "")
            if ctype == "keyword":
                parts.append(f"内容包含「{value}」")
            elif ctype == "field_equals":
                parts.append(f"字段 {cond.get('path') or '?'} 等于「{value}」")
            elif ctype == "field_contains":
                parts.append(f"字段 {cond.get('path') or '?'} 包含「{value}」")
        cond_text = joiner.join(parts) or "任意消息"
    when = "符合条件时通知" if (task.get("notify_when") or "matched") == "matched" else "不符合条件时通知"
    return f"{cond_text} · {when}"


def _mask(value: str | None) -> str:
    if not value:
        return ""
    if len(value) <= 6:
        return "*" * len(value)
    return value[:3] + "*" * (len(value) - 6) + value[-3:]


def describe_notifiers(notifiers: list[dict[str, Any]] | None) -> str:
    """把任务自带的渠道配置概括成一行，用于列表展示。"""
    parts: list[str] = []
    for notifier in notifiers or []:
        if not isinstance(notifier, dict):
            continue
        ctype = notifier.get("type") or ""
        cfg = notifier.get("config") or {}
        label = CHANNEL_TYPES.get(ctype, ctype)
        if ctype == "webhook":
            detail = str(cfg.get("url") or "未配置 URL")
        elif ctype == "websocket":
            detail = str(cfg.get("url") or "未配置 URL")
        elif ctype == "email":
            detail = str(cfg.get("to") or "未配置收件人")
        elif ctype == "mail_gateway":
            detail = f"收件人 {cfg.get('to') or '未配置'} · 中转 Key {_mask(cfg.get('api_key')) or '未配置'}"
        elif ctype == "pushplus":
            detail = f"群组 {cfg.get('topic') or '无'} · Token {_mask(cfg.get('token'))}"
        elif ctype == "xxtui":
            detail = f"通道 {cfg.get('channel') or '默认'} · Key {_mask(cfg.get('token'))}"
        elif ctype in ("feishu", "wecom", "dingtalk", "discord"):
            detail = f"Webhook {_mask(cfg.get('webhook_url')) or '未配置'}"
        elif ctype == "bark":
            detail = f"服务器 {cfg.get('server') or 'https://api.day.app'} · Key {_mask(cfg.get('key'))}"
        elif ctype == "serverchan":
            detail = f"SendKey {_mask(cfg.get('sendkey'))}"
        elif ctype == "gotify":
            detail = f"服务器 {cfg.get('server') or '未配置'} · Token {_mask(cfg.get('token'))}"
        elif ctype == "ntfy":
            detail = f"{cfg.get('server') or 'https://ntfy.sh'}/{cfg.get('topic') or '未配置主题'}"
        elif ctype == "telegram":
            detail = f"Chat {cfg.get('chat_id') or '未配置'} · Token {_mask(cfg.get('bot_token'))}"
        elif ctype == "onebot":
            target = f"群 {cfg.get('group_id')}" if cfg.get("group_id") else f"用户 {cfg.get('user_id') or '未配置'}"
            detail = f"{cfg.get('api_base') or '未配置地址'} · {target}"
        else:
            detail = ""
        parts.append(f"{label}（{detail}）" if detail else label)
    return "、".join(parts) if parts else "未配置通知渠道"


def describe_scope(task: dict[str, Any]) -> str:
    scope = task.get("scope_type") or "today"
    if scope == "today":
        return f"今日 {int(task.get('day_start_hour') if task.get('day_start_hour') is not None else 4):02d}:00 起"
    if scope == "recent":
        return f"最近 {int(task.get('scope_hours') or 24)} 小时"
    if scope == "recent_min":
        return f"最近 {int(task.get('scope_minutes') or 10)} 分钟"
    return "全部历史"


def compute_window(task: dict[str, Any], now: datetime) -> tuple[datetime | None, datetime]:
    scope = task.get("scope_type") or "today"
    if scope == "today":
        hour = int(task.get("day_start_hour") if task.get("day_start_hour") is not None else 4)
        hour = max(0, min(23, hour))
        start = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if start > now:
            start -= timedelta(days=1)
        return start, now
    if scope == "recent":
        hours = max(1, int(task.get("scope_hours") or 24))
        return now - timedelta(hours=hours), now
    if scope == "recent_min":
        minutes = max(1, int(task.get("scope_minutes") or 10))
        return now - timedelta(minutes=minutes), now
    return None, now


def _parse_json_body(row: dict[str, Any]) -> Any:
    for key in ("body", "text_content"):
        raw = row.get(key)
        if not raw:
            continue
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            continue
    return None


def _extract_field(obj: Any, path: str) -> Any:
    current = obj
    for seg in (path or "").split("."):
        if not seg:
            return None
        if isinstance(current, dict):
            if seg not in current:
                return None
            current = current[seg]
        elif isinstance(current, list):
            try:
                current = current[int(seg)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return current


def _value_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _message_text(row: dict[str, Any]) -> str:
    raw = "\n".join([row.get("text_content") or "", row.get("body") or ""])
    return raw + "\n" + decode_unicode_escapes(raw)


def _condition_matches(cond: dict[str, Any], row: dict[str, Any], json_obj: Any) -> bool:
    ctype = cond.get("type") or "keyword"
    expected = str(cond.get("value") or "")
    if ctype == "keyword":
        if not expected:
            return True
        return expected.casefold() in _message_text(row).casefold()
    if ctype in ("field_equals", "field_contains"):
        path = str(cond.get("path") or "").strip()
        if not path:
            return False
        actual = _value_to_text(_extract_field(json_obj, path))
        if ctype == "field_equals":
            return actual == expected
        return expected.casefold() in actual.casefold()
    return False


def evaluate_task(task: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """按任务条件判断消息；返回匹配结果与是否需要通知。"""
    conditions = task.get("conditions") or []
    logic = task.get("condition_logic") or "all"
    matched_rows: list[dict[str, Any]] = []
    for row in rows:
        if not conditions:
            matched_rows.append(row)
            continue
        json_obj = _parse_json_body(row)
        results = [_condition_matches(cond, row, json_obj) for cond in conditions]
        ok = all(results) if logic == "all" else any(results)
        if ok:
            matched_rows.append(row)
    matched = bool(matched_rows)
    notify_when = task.get("notify_when") or "matched"
    should_notify = matched if notify_when == "matched" else not matched
    return {"matched": matched, "matched_rows": matched_rows, "should_notify": should_notify}


def build_notification(
    task: dict[str, Any],
    session_name: str,
    window_start: datetime | None,
    window_end: datetime,
    evaluation: dict[str, Any],
    display_fields: list[str] | None = None,
) -> dict[str, Any]:
    matched_rows = evaluation.get("matched_rows") or []
    matched = bool(evaluation.get("matched"))
    title = task.get("title") or ""
    task_name = task.get("name") or "定时任务"
    subject = f"[{session_name}] {task_name}"
    start_text = window_start.strftime("%Y-%m-%d %H:%M:%S") if window_start else "最早"
    end_text = window_end.strftime("%Y-%m-%d %H:%M:%S")
    result_line = (
        f"找到 {len(matched_rows)} 条符合条件的消息"
        if matched
        else "未找到符合条件的消息"
    )
    lines = [
        f"会话：{session_name}（{title}）",
        f"任务：{task_name}",
        f"时间范围：{start_text} ~ {end_text}",
        f"判断结果：{result_line}",
        f"通知规则：{describe_conditions(task)}",
    ]
    matches_payload = []
    for idx, row in enumerate(matched_rows[:10], start=1):
        received = row.get("received_at")
        received_text = received.strftime("%Y-%m-%d %H:%M:%S") if isinstance(received, datetime) else str(received or "")
        summary = clean_summary((row.get("body") or row.get("text_content") or "")[:500])[:300]
        key_fields = extract_key_fields(row.get("body"), display_fields or [], max_len=160)
        kf_text = " ".join(f"{f['label']}={f['value']}" for f in key_fields[:6])
        line = f"#{idx} {received_text}"
        if kf_text:
            line += f" | {kf_text}"
        if summary:
            line += f"\n   {summary}"
        lines.append(line)
        matches_payload.append(
            {
                "id": row.get("id"),
                "received_at": received_text,
                "summary": summary,
                "key_fields": key_fields,
            }
        )
    if len(matched_rows) > 10:
        lines.append(f"…另有 {len(matched_rows) - 10} 条匹配消息未展示")
    body = "\n".join(lines)
    payload = {
        "event": "webhook_hub.task",
        "task": {
            "id": task.get("id"),
            "name": task_name,
            "session": title,
            "session_name": session_name,
        },
        "result": {
            "matched": matched,
            "notify_when": task.get("notify_when") or "matched",
            "match_count": len(matched_rows),
            "window_start": window_start.strftime("%Y-%m-%d %H:%M:%S") if window_start else None,
            "window_end": end_text,
        },
        "title": subject,
        "message": body,
        "matches": matches_payload,
    }
    return {"subject": subject, "body": body, "payload": payload}


# ---------- 通知渠道 ----------
def parse_header_lines(raw: str | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for line in (raw or "").replace("\r", "\n").split("\n"):
        line = line.strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        if key.strip():
            headers[key.strip()] = value.strip()
    return headers


def _http_read(req: urllib.request.Request, timeout: int = 12) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"连接失败：{exc.reason}") from exc


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json", "Accept": "application/json"}
    req_headers.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    _status, text = _http_read(req)
    try:
        return json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        return {"raw": text}


def send_webhook(config: dict[str, Any], subject: str, body: str, payload: dict[str, Any]) -> str:
    url = str(config.get("url") or "").strip()
    if not url:
        raise RuntimeError("Webhook URL 未配置")
    method = str(config.get("method") or "POST").upper()
    headers = parse_header_lines(config.get("headers"))
    if method == "GET":
        if "{title}" in url or "{content}" in url:
            url = url.replace("{title}", urllib.parse.quote(subject)).replace(
                "{content}", urllib.parse.quote(body)
            )
        else:
            query = urllib.parse.urlencode({"title": subject, "content": body})
            url += ("&" if "?" in url else "?") + query
        req = urllib.request.Request(url, headers=headers, method="GET")
    else:
        template = str(config.get("body_template") or "")
        if template:
            rendered = (
                template.replace("{title}", subject)
                .replace("{content}", body)
                .replace("{json}", json.dumps(payload, ensure_ascii=False))
            )
            data = rendered.encode("utf-8")
            headers.setdefault("Content-Type", str(config.get("content_type") or "application/json"))
        else:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
    status, text = _http_read(req)
    if status >= 400:
        raise RuntimeError(f"HTTP {status}: {text[:200]}")
    return "ok"


def send_websocket(config: dict[str, Any], subject: str, body: str, payload: dict[str, Any]) -> str:
    url = str(config.get("url") or "").strip()
    if not url:
        raise RuntimeError("WebSocket URL 未配置")
    try:
        from websockets.sync.client import connect
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("未安装 websockets 依赖") from exc
    headers = parse_header_lines(config.get("headers"))
    try:
        with connect(url, additional_headers=headers or None, open_timeout=10, close_timeout=5) as ws:
            ws.send(json.dumps(payload, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"WebSocket 发送失败：{exc}") from exc
    return "ok"


def send_email(settings, config: dict[str, Any], subject: str, body: str) -> str:
    recipients = [x.strip() for x in re.split(r"[,;\n]+", str(config.get("to") or "")) if x.strip()]
    if not recipients:
        raise RuntimeError("收件人未配置")
    host = str(config.get("smtp_host") or "").strip()
    user = str(config.get("smtp_user") or "").strip()
    password = str(config.get("smtp_password") or "")
    if not host:
        raise RuntimeError("SMTP 服务器未配置")
    if not user:
        raise RuntimeError("SMTP 账号未配置")
    if not password:
        raise RuntimeError("SMTP 授权码未配置")
    try:
        port = int(config.get("smtp_port") or 465)
    except (TypeError, ValueError):
        raise RuntimeError("SMTP 端口无效")
    if port < 1 or port > 65535:
        raise RuntimeError("SMTP 端口无效")
    from_name = str(config.get("smtp_from_name") or "Webhook Hub").strip() or "Webhook Hub"
    prefix = str(config.get("subject_prefix") or "").strip()
    full_subject = f"{prefix}{subject}" if prefix else subject
    msg = MIMEMultipart()
    sender = user
    msg["From"] = formataddr((from_name, sender))
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = Header(full_subject, "utf-8")
    msg.attach(MIMEText(body, "plain", "utf-8"))
    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=15, context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(host, port, timeout=15)
        with server:
            if port != 465:
                server.starttls(context=ssl.create_default_context())
            server.login(user, password)
            server.sendmail(sender, recipients, msg.as_string())
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"邮件发送失败：{exc}") from exc
    return "ok"


def send_mail_gateway(settings, config: dict[str, Any], subject: str, body: str) -> str:
    """通过飞牛「邮件网关」（mail-gateway）的 HTTP 发信 API 发送，授权码池与均衡由中转站负责。"""
    recipients = [x.strip() for x in re.split(r"[,;\n]+", str(config.get("to") or "")) if x.strip()]
    if not recipients:
        raise RuntimeError("收件人未配置")
    api_base = str(config.get("api_base") or MAIL_GATEWAY_DEFAULT_BASE).strip().rstrip("/")
    if not (api_base.startswith("http://") or api_base.startswith("https://")):
        raise RuntimeError("邮件网关地址需以 http:// 或 https:// 开头")
    api_key = str(config.get("api_key") or "").strip()
    if not api_key:
        raise RuntimeError("邮件网关调用密钥未配置")
    prefix = str(config.get("subject_prefix") or "").strip()
    full_subject = f"{prefix}{subject}" if prefix else subject
    payload: dict[str, Any] = {
        "to": recipients,
        "subject": full_subject,
        "text": body,
    }
    from_addr = str(config.get("from") or "").strip()
    if from_addr:
        payload["from"] = from_addr
    req = urllib.request.Request(
        f"{api_base}/api/v1/send",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json", "X-API-Key": api_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            status = resp.status
            text = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = exc.code
        text = exc.read().decode("utf-8", errors="replace")[:500]
    except urllib.error.URLError as exc:
        raise RuntimeError(f"邮件网关连接失败：{exc.reason}") from exc
    try:
        result = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        result = {}
    if not isinstance(result, dict):
        result = {}
    if status >= 400 or result.get("ok") is False:
        code = result.get("code") or f"http_{status}"
        message = result.get("error") or result.get("message") or text[:200]
        raise RuntimeError(f"邮件网关返回失败（{code}）：{message}")
    return "ok"


def send_pushplus(config: dict[str, Any], subject: str, body: str) -> str:
    token = str(config.get("token") or "").strip()
    if not token:
        raise RuntimeError("PushPlus token 未配置")
    url = str(config.get("api_base") or "https://www.pushplus.plus/send").strip()
    payload: dict[str, Any] = {
        "token": token,
        "title": subject,
        "content": body,
        "template": str(config.get("template") or "txt"),
    }
    topic = str(config.get("topic") or "").strip()
    if topic:
        payload["topic"] = topic
    result = _post_json(url, payload)
    if isinstance(result, dict) and result.get("code") not in (None, 200):
        raise RuntimeError(f"PushPlus 返回失败：{result.get('msg') or result}")
    return "ok"


def send_xxtui(config: dict[str, Any], subject: str, body: str) -> str:
    token = str(config.get("token") or "").strip()
    if not token:
        raise RuntimeError("XXTUI API Key 未配置")
    base = str(config.get("api_base") or XXTUI_DEFAULT_BASE).strip().rstrip("/")
    if base in ("https://wx.xtuis.cn", "http://wx.xtuis.cn"):
        base = XXTUI_DEFAULT_BASE
    url = f"{base}/xxtui/{urllib.parse.quote(token, safe='')}"
    form: dict[str, str] = {
        "title": subject[:20],
        "content": body[:4000],
        "from": "Webhook Hub",
    }
    channel = str(config.get("channel") or "").strip()
    if channel:
        form["channel"] = channel
    req = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(form).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8", "Accept": "application/json"},
        method="POST",
    )
    status, text = _http_read(req)
    if status >= 400:
        raise RuntimeError(f"HTTP {status}: {text[:200]}")
    try:
        result = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        result = {}
    if isinstance(result, dict):
        code = result.get("code")
        if (code is not None and str(code) not in ("200", "0", "true")) or result.get("success") is False:
            raise RuntimeError(f"XXTUI 返回失败：{result.get('msg') or result.get('message') or result}")
    return "ok"


def _require_url(value: Any, label: str) -> str:
    url = str(value or "").strip()
    if not url:
        raise RuntimeError(f"{label}未配置")
    if not url.startswith(("http://", "https://")):
        raise RuntimeError(f"{label}必须以 http:// 或 https:// 开头")
    return url


def _post_form(url: str, form: dict[str, Any], headers: dict[str, str] | None = None) -> tuple[int, str]:
    req_headers = {
        "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        "Accept": "application/json",
    }
    req_headers.update(headers or {})
    req = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(form).encode("utf-8"),
        headers=req_headers,
        method="POST",
    )
    return _http_read(req)


def send_feishu(config: dict[str, Any], subject: str, body: str) -> str:
    url = _require_url(config.get("webhook_url"), "飞书 Webhook 地址")
    payload: dict[str, Any] = {
        "msg_type": "text",
        "content": {"text": f"{subject}\n\n{body}"},
    }
    secret = str(config.get("secret") or "").strip()
    if secret:
        timestamp = str(int(time.time()))
        string_to_sign = f"{timestamp}\n{secret}"
        sign = base64.b64encode(
            hmac.new(string_to_sign.encode("utf-8"), b"", hashlib.sha256).digest()
        ).decode("utf-8")
        payload["timestamp"] = timestamp
        payload["sign"] = sign
    result = _post_json(url, payload)
    code = result.get("code", result.get("StatusCode")) if isinstance(result, dict) else None
    if code not in (None, 0):
        raise RuntimeError(f"飞书返回失败：{result.get('msg') or result.get('StatusMessage') or result}")
    return "ok"


def send_wecom(config: dict[str, Any], subject: str, body: str) -> str:
    url = _require_url(config.get("webhook_url"), "企业微信 Webhook 地址")
    payload = {"msgtype": "text", "text": {"content": f"{subject}\n\n{body}"}}
    result = _post_json(url, payload)
    code = result.get("errcode") if isinstance(result, dict) else None
    if code not in (None, 0):
        raise RuntimeError(f"企业微信返回失败：{result.get('errmsg') or result}")
    return "ok"


def send_dingtalk(config: dict[str, Any], subject: str, body: str) -> str:
    url = _require_url(config.get("webhook_url"), "钉钉 Webhook 地址")
    secret = str(config.get("secret") or "").strip()
    if secret:
        timestamp = str(int(time.time() * 1000))
        string_to_sign = f"{timestamp}\n{secret}"
        sign = base64.b64encode(
            hmac.new(secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256).digest()
        ).decode("utf-8")
        query = urllib.parse.urlencode({"timestamp": timestamp, "sign": sign})
        url += ("&" if "?" in url else "?") + query
    payload = {"msgtype": "text", "text": {"content": f"{subject}\n\n{body}"}}
    result = _post_json(url, payload)
    code = result.get("errcode") if isinstance(result, dict) else None
    if code not in (None, 0):
        raise RuntimeError(f"钉钉返回失败：{result.get('errmsg') or result}")
    return "ok"


def send_bark(config: dict[str, Any], subject: str, body: str) -> str:
    server = str(config.get("server") or "https://api.day.app").strip().rstrip("/")
    _require_url(server, "Bark 服务器地址")
    key = str(config.get("key") or "").strip()
    if not key:
        raise RuntimeError("Bark 设备 Key 未配置")
    payload: dict[str, Any] = {"device_key": key, "title": subject, "body": body}
    group = str(config.get("group") or "").strip()
    if group:
        payload["group"] = group
    result = _post_json(f"{server}/push", payload)
    code = result.get("code") if isinstance(result, dict) else None
    if code not in (None, 200):
        raise RuntimeError(f"Bark 返回失败：{result.get('message') or result}")
    return "ok"


def send_serverchan(config: dict[str, Any], subject: str, body: str) -> str:
    key = str(config.get("sendkey") or "").strip()
    if not key:
        raise RuntimeError("Server酱 SendKey 未配置")
    base = str(config.get("api_base") or "https://sctapi.ftqq.com").strip().rstrip("/")
    _require_url(base, "Server酱接口地址")
    url = f"{base}/{urllib.parse.quote(key, safe='')}.send"
    status, text = _post_form(url, {"title": subject[:32], "desp": body})
    if status >= 400:
        raise RuntimeError(f"HTTP {status}: {text[:200]}")
    try:
        result = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        result = {}
    code = result.get("code") if isinstance(result, dict) else None
    if code not in (None, 0):
        raise RuntimeError(f"Server酱返回失败：{result.get('message') or result.get('msg') or result}")
    return "ok"


def send_gotify(config: dict[str, Any], subject: str, body: str) -> str:
    server = _require_url(config.get("server"), "Gotify 服务器地址").rstrip("/")
    token = str(config.get("token") or "").strip()
    if not token:
        raise RuntimeError("Gotify Token 未配置")
    try:
        priority = int(config.get("priority") if config.get("priority") not in (None, "") else 5)
    except (TypeError, ValueError):
        raise RuntimeError("Gotify 优先级必须是整数")
    url = f"{server}/message?token={urllib.parse.quote(token, safe='')}"
    result = _post_json(url, {"title": subject, "message": body, "priority": priority})
    if isinstance(result, dict) and result.get("error"):
        raise RuntimeError(f"Gotify 返回失败：{result.get('error')}")
    return "ok"


def send_ntfy(config: dict[str, Any], subject: str, body: str) -> str:
    server = str(config.get("server") or "https://ntfy.sh").strip().rstrip("/")
    _require_url(server, "ntfy 服务器地址")
    topic = str(config.get("topic") or "").strip()
    if not topic:
        raise RuntimeError("ntfy Topic 未配置")
    try:
        priority = int(config.get("priority") if config.get("priority") not in (None, "") else 3)
    except (TypeError, ValueError):
        raise RuntimeError("ntfy 优先级必须是 1-5 的整数")
    payload: dict[str, Any] = {"topic": topic, "title": subject, "message": body, "priority": priority}
    headers: dict[str, str] = {}
    token = str(config.get("token") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    result = _post_json(f"{server}/", payload, headers=headers)
    if isinstance(result, dict) and result.get("error"):
        raise RuntimeError(f"ntfy 返回失败：{result.get('error')}")
    return "ok"


def send_telegram(config: dict[str, Any], subject: str, body: str) -> str:
    token = str(config.get("bot_token") or "").strip()
    if not token:
        raise RuntimeError("Telegram Bot Token 未配置")
    chat_id = str(config.get("chat_id") or "").strip()
    if not chat_id:
        raise RuntimeError("Telegram Chat ID 未配置")
    api_base = str(config.get("api_base") or "https://api.telegram.org").strip().rstrip("/")
    _require_url(api_base, "Telegram API 地址")
    url = f"{api_base}/bot{urllib.parse.quote(token, safe=':')}/sendMessage"
    text = f"{subject}\n\n{body}"
    result = _post_json(url, {"chat_id": chat_id, "text": text[:4096], "disable_web_page_preview": True})
    if isinstance(result, dict) and result.get("ok") is False:
        raise RuntimeError(f"Telegram 返回失败：{result.get('description') or result}")
    return "ok"


def send_discord(config: dict[str, Any], subject: str, body: str) -> str:
    url = _require_url(config.get("webhook_url"), "Discord Webhook 地址")
    content = f"{subject}\n\n{body}"[:2000]
    _post_json(url, {"content": content, "allowed_mentions": {"parse": []}})
    return "ok"


def send_onebot(config: dict[str, Any], subject: str, body: str) -> str:
    api_base = _require_url(config.get("api_base") or "http://127.0.0.1:3000", "OneBot API 地址").rstrip("/")
    token = str(config.get("token") or "").strip()
    group_id = str(config.get("group_id") or "").strip()
    user_id = str(config.get("user_id") or "").strip()
    if not group_id and not user_id:
        raise RuntimeError("OneBot 群号或 QQ 号至少填写一个")
    message = f"{subject}\n\n{body}"
    if group_id:
        url = f"{api_base}/send_group_msg"
        payload: dict[str, Any] = {
            "group_id": int(group_id) if group_id.isdigit() else group_id,
            "message": message,
        }
    else:
        url = f"{api_base}/send_private_msg"
        payload = {
            "user_id": int(user_id) if user_id.isdigit() else user_id,
            "message": message,
        }
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    result = _post_json(url, payload, headers=headers)
    if isinstance(result, dict):
        retcode = result.get("retcode")
        status = str(result.get("status") or "")
        if retcode not in (None, 0) or status == "failed":
            raise RuntimeError(f"OneBot 返回失败：{result.get('message') or result.get('wording') or result}")
    return "ok"


def send_notification(settings, channel: dict[str, Any], notif: dict[str, Any]) -> str:
    ctype = channel.get("type") or ""
    config = channel.get("config") or {}
    subject = notif.get("subject") or ""
    body = notif.get("body") or ""
    payload = notif.get("payload") or {}
    if ctype == "webhook":
        return send_webhook(config, subject, body, payload)
    if ctype == "websocket":
        return send_websocket(config, subject, body, payload)
    if ctype == "email":
        return send_email(settings, config, subject, body)
    if ctype == "mail_gateway":
        return send_mail_gateway(settings, config, subject, body)
    if ctype == "feishu":
        return send_feishu(config, subject, body)
    if ctype == "wecom":
        return send_wecom(config, subject, body)
    if ctype == "dingtalk":
        return send_dingtalk(config, subject, body)
    if ctype == "bark":
        return send_bark(config, subject, body)
    if ctype == "serverchan":
        return send_serverchan(config, subject, body)
    if ctype == "gotify":
        return send_gotify(config, subject, body)
    if ctype == "ntfy":
        return send_ntfy(config, subject, body)
    if ctype == "pushplus":
        return send_pushplus(config, subject, body)
    if ctype == "xxtui":
        return send_xxtui(config, subject, body)
    if ctype == "telegram":
        return send_telegram(config, subject, body)
    if ctype == "discord":
        return send_discord(config, subject, body)
    if ctype == "onebot":
        return send_onebot(config, subject, body)
    raise RuntimeError(f"不支持的通知渠道类型：{ctype}")


def send_channel_with_retry(settings, channel: dict[str, Any], notif: dict[str, Any]) -> dict[str, Any]:
    """单渠道发送：失败按指数退避重试，返回结果、耗时与尝试次数。"""
    max_attempts = max(1, int(getattr(settings, "notify_retry_attempts", 3) or 3))
    delay_ms = max(0, int(getattr(settings, "notify_retry_delay_ms", 500) or 0))
    started = time.monotonic()
    last_error = ""
    for attempt in range(1, max_attempts + 1):
        try:
            send_notification(settings, channel, notif)
            return {
                "ok": True,
                "error": "",
                "attempts": attempt,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
            if attempt < max_attempts and delay_ms > 0:
                time.sleep(min(delay_ms * (2 ** (attempt - 1)) / 1000.0, 5.0))
    return {
        "ok": False,
        "error": last_error,
        "attempts": max_attempts,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


def send_test_notification(settings, notifier: dict[str, Any], name: str | None = None) -> str:
    now_text = now_naive().strftime("%Y-%m-%d %H:%M:%S")
    label = name or CHANNEL_TYPES.get(notifier.get("type") or "", notifier.get("type") or "")
    subject = f"[Webhook Hub] 测试通知 - {label}"
    body = f"通知渠道「{label}」测试发送成功。\n发送时间：{now_text}"
    payload = {
        "event": "webhook_hub.test",
        "title": subject,
        "message": body,
        "sent_at": now_text,
    }
    return send_notification(settings, notifier, {"subject": subject, "body": body, "payload": payload})


def send_test_task_notification(settings, task: dict[str, Any]) -> tuple[int, list[str]]:
    """向任务自己配置的每条通知渠道发送测试通知，返回 (成功数, 失败说明列表)。"""
    notifiers = [n for n in (task.get("notifiers") or []) if isinstance(n, dict) and n.get("type") in CHANNEL_TYPES]
    if not notifiers:
        raise RuntimeError("该任务还没有配置通知渠道")
    ok_count = 0
    failures: list[str] = []
    for notifier in notifiers:
        label = CHANNEL_TYPES.get(notifier.get("type") or "", notifier.get("type") or "")
        try:
            send_test_notification(settings, notifier, label)
            ok_count += 1
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{label}: {exc}")
    if ok_count == 0:
        raise RuntimeError("；".join(failures))
    return ok_count, failures


# ---------- 任务执行 ----------
def task_due(task: dict[str, Any], now: datetime) -> bool:
    from croniter import croniter

    if not task.get("enabled", True):
        return False
    last = task.get("last_run_at")
    if isinstance(last, datetime) and last.strftime("%Y%m%d%H%M") == now.strftime("%Y%m%d%H%M"):
        return False
    for line in split_cron_lines(task.get("cron_expr")):
        try:
            if croniter.match(line, now):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _record_run(
    store,
    task_id: int | None,
    ran_at: datetime,
    status: str,
    message: str,
    *,
    task: dict[str, Any] | None = None,
    manual: bool = False,
) -> None:
    if task_id is None:
        return
    updater = getattr(store, "record_task_run", None)
    if not callable(updater):
        return
    extra = {
        "title": (task or {}).get("title") or "",
        "task_name": (task or {}).get("name") or "",
        "trigger": "manual" if manual else "schedule",
    }
    try:
        updater(task_id, ran_at=ran_at, status=status, message=message, **extra)
    except TypeError:
        # 兼容旧版仅支持 (task_id, ran_at, status, message) 的存储实现
        try:
            updater(task_id, ran_at=ran_at, status=status, message=message)
        except Exception as exc:  # noqa: BLE001
            log.warning("记录任务 %s 运行结果失败: %s", task_id, exc)
    except Exception as exc:  # noqa: BLE001
        log.warning("记录任务 %s 运行结果失败: %s", task_id, exc)


def run_task(store, settings, task: dict[str, Any], now: datetime | None = None, manual: bool = False) -> dict[str, Any]:
    now_dt = now or now_naive()
    task_id = task.get("id")
    title = task.get("title") or ""
    try:
        window_start, window_end = compute_window(task, now_dt)
        rows = store.list_messages_full(
            source=title,
            since=window_start,
            until=window_end,
            limit=1000,
        )
        evaluation = evaluate_task(task, rows or [])
        if not evaluation["should_notify"]:
            msg = (
                f"命中 {len(evaluation['matched_rows'])} 条消息，未达到通知条件"
                if evaluation["matched"]
                else "未命中消息，未达到通知条件"
            )
            _record_run(store, task_id, now_dt, "skipped", msg, task=task, manual=manual)
            log.info("任务 %s(%s) 跳过通知：%s", task.get("name"), task_id, msg)
            return {"status": "skipped", "message": msg, "matched": evaluation["matched"], "notified": 0}

        session = store.get_title(title) if hasattr(store, "get_title") else None
        session_name = (session or {}).get("display_name") or title
        display_fields = (session or {}).get("display_fields") or []
        notif = build_notification(task, session_name, window_start, window_end, evaluation, display_fields)

        channels = [
            n for n in (task.get("notifiers") or [])
            if isinstance(n, dict) and n.get("type") in CHANNEL_TYPES
        ]
        if not channels:
            msg = "该任务还没有配置通知渠道"
            _record_run(store, task_id, now_dt, "failed", msg, task=task, manual=manual)
            return {"status": "failed", "message": msg, "matched": evaluation["matched"], "notified": 0}

        # 多渠道并行发送：单渠道失败自动重试，按原配置顺序汇总结果
        if len(channels) == 1:
            outcomes = [send_channel_with_retry(settings, channels[0], notif)]
        else:
            with ThreadPoolExecutor(
                max_workers=min(8, len(channels)),
                thread_name_prefix="notify",
            ) as pool:
                futures = [pool.submit(send_channel_with_retry, settings, ch, notif) for ch in channels]
                outcomes = [future.result() for future in futures]

        ok_count = 0
        failures: list[str] = []
        for channel, outcome in zip(channels, outcomes):
            label = CHANNEL_TYPES.get(channel.get("type") or "", channel.get("type") or "通知渠道")
            if outcome["ok"]:
                ok_count += 1
                log.info(
                    "任务 %s 通知渠道 %s 发送成功（耗时 %s ms，尝试 %s 次）",
                    task_id,
                    label,
                    outcome["elapsed_ms"],
                    outcome["attempts"],
                )
            else:
                failures.append(
                    f"{label}: {outcome['error']}（尝试 {outcome['attempts']} 次，耗时 {outcome['elapsed_ms']} ms）"
                )
                log.warning(
                    "任务 %s 通知渠道 %s 发送失败（耗时 %s ms，尝试 %s 次）: %s",
                    task_id,
                    label,
                    outcome["elapsed_ms"],
                    outcome["attempts"],
                    outcome["error"],
                )

        if failures and ok_count == 0:
            status = "failed"
            msg = "通知发送失败：" + "；".join(failures)
        elif failures:
            status = "partial"
            msg = f"成功 {ok_count}/{len(channels)} 个渠道；失败：" + "；".join(failures)
        else:
            status = "notified"
            msg = f"已通知 {ok_count} 个渠道（命中 {len(evaluation['matched_rows'])} 条消息）"
        _record_run(store, task_id, now_dt, status, msg, task=task, manual=manual)
        log.info("任务 %s(%s) 执行完成：%s", task.get("name"), task_id, msg)
        return {"status": status, "message": msg, "matched": evaluation["matched"], "notified": ok_count}
    except Exception as exc:  # noqa: BLE001
        msg = f"任务执行异常：{exc}"
        log.exception("任务 %s(%s) 执行异常", task.get("name"), task_id)
        _record_run(store, task_id, now_dt, "failed", msg, task=task, manual=manual)
        return {"status": "failed", "message": msg, "matched": False, "notified": 0}


def run_due_tasks(store, settings, now: datetime | None = None) -> list[dict[str, Any]]:
    now_dt = now or now_naive()
    results: list[dict[str, Any]] = []
    try:
        tasks = store.list_tasks(enabled_only=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("读取定时任务失败: %s", exc)
        return results
    for task in tasks:
        try:
            if not task_due(task, now_dt):
                continue
            result = run_task(store, settings, task, now=now_dt)
            results.append({"task_id": task.get("id"), "name": task.get("name"), **result})
        except Exception as exc:  # noqa: BLE001
            log.exception("调度任务 %s 异常", task.get("id"))
            _record_run(store, task.get("id"), now_dt, "failed", f"调度异常：{exc}", task=task)
    return results


async def scheduler_loop(store, settings) -> None:
    """后台循环：按 cron 检查并执行会话定时任务。"""
    while True:
        try:
            ran = await asyncio.to_thread(run_due_tasks, store, settings)
            for item in ran:
                log.info("定时任务触发：%s(%s) -> %s", item.get("name"), item.get("task_id"), item.get("status"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("定时任务调度循环异常（稍后重试）: %s", exc)
        await asyncio.sleep(settings.task_poll_interval_seconds)