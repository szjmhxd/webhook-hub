#!/usr/bin/env python3
"""一键在青龙面板创建/更新「每日委托奖励」检查所需环境变量，并创建/更新定时任务。

用法（在本地 Windows 或 NAS 上执行均可，只依赖 Python 标准库）：
  python setup_qinglong_daily_reward.py --base-url http://100.100.10.77:5700 --username szjmhxd

执行后会依次提示输入（不回显）：青龙登录密码、bettergi 查询 Token、163 邮箱授权码。
然后自动：
  1. 创建或更新全部环境变量（已有同名变量则更新，不会重复创建）
  2. 创建或更新定时任务「每日委托奖励检查」（默认每天 21:00 执行 my/check_daily_reward.py）

可选参数：
  --schedule "0 21 * * *"        cron 表达式
  --script-path my/check_daily_reward.py
  --day-start-hour 4             业务日界小时（0 = 自然日 0 点）
  --source bettergi
  --keyword-daily 每日委托奖励
  --keyword-claimed 已领取
  --base-url / --username / --password / --read-token / --mail-pass（不传则交互输入）
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_BASE_URL = "http://100.100.10.77:5700"
DEFAULT_USERNAME = "szjmhxd"
DEFAULT_SCHEDULE = "0 11 * * *"
DEFAULT_SCRIPT_PATH = "my/check_daily_reward.py"
DEFAULT_CRON_NAME = "每日委托奖励检查"

# 绕过系统代理，避免访问局域网青龙时被 HTTP_PROXY 带到代理服务器
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class QinglongError(RuntimeError):
    pass


class QinglongClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    def request(self, method: str, path: str, *, params=None, body=None, token=None):
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with _OPENER.open(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise QinglongError(f"{method} {path} 返回 HTTP {exc.code}: {detail[:300]}") from exc
        except urllib.error.URLError as exc:
            raise QinglongError(
                f"无法连接青龙面板 {self.base_url}：{exc.reason}（请检查地址/端口以及青龙容器是否运行）"
            ) from exc

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise QinglongError(f"{method} {path} 返回的不是 JSON：{raw[:300]}") from exc

        code = payload.get("code")
        if code != 200:
            msg = payload.get("message") or payload.get("msg") or raw[:300]
            if code == 420:
                msg += "（青龙开启了二次验证，请先在面板「系统设置 → 应用设置」创建应用并用 OpenAPI 调用）"
            raise QinglongError(f"{method} {path} 失败（code={code}）：{msg}")
        return payload.get("data")

    def login(self, username: str, password: str) -> str:
        data = self.request(
            "POST", "/api/user/login", body={"username": username, "password": password}
        )
        token = (data or {}).get("token")
        if not token:
            raise QinglongError("登录成功但返回中没有 token，请检查账号密码或青龙版本")
        return token


def _as_list(data):
    """兼容青龙不同版本 list 接口返回 [] 或 {data: []} / {items: []}。"""
    if data is None:
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("data", "items", "list"):
            value = data.get(key)
            if isinstance(value, list):
                return value
    return []


def list_envs(client: QinglongClient, token: str):
    return _as_list(client.request("GET", "/api/envs", params={"searchValue": ""}, token=token))


def list_crons(client: QinglongClient, token: str):
    return _as_list(client.request("GET", "/api/crons", params={"searchValue": ""}, token=token))


def mask(value: str) -> str:
    if len(value) <= 6:
        return "*" * len(value)
    return value[:3] + "*" * (len(value) - 6) + value[-3:]


def upsert_envs(client: QinglongClient, token: str, env_defs):
    existing = {}
    for item in list_envs(client, token):
        name = item.get("name")
        if name and name not in existing:
            existing[name] = item

    created, updated = [], []
    for name, value, remarks in env_defs:
        old = existing.get(name)
        if old:
            env_id = old.get("id")
            client.request(
                "PUT",
                "/api/envs",
                body={"id": env_id, "name": name, "value": value, "remarks": remarks},
                token=token,
            )
            if old.get("status") == 1 and env_id is not None:
                # 已存在但被禁用时顺带启用
                client.request("PUT", "/api/envs/enable", body=[env_id], token=token)
            updated.append(name)
        else:
            client.request(
                "POST",
                "/api/envs",
                body=[{"name": name, "value": value, "remarks": remarks}],
                token=token,
            )
            created.append(name)

    # 新建后确认都是启用状态
    fresh = {item.get("name"): item for item in list_envs(client, token)}
    disabled_ids = [
        item.get("id")
        for name in created
        for item in [fresh.get(name)]
        if item and item.get("status") == 1 and item.get("id") is not None
    ]
    if disabled_ids:
        client.request("PUT", "/api/envs/enable", body=disabled_ids, token=token)

    return created, updated


def upsert_cron(client: QinglongClient, token: str, *, name: str, command: str, schedule: str):
    crons = list_crons(client, token)
    found = next((c for c in crons if c.get("name") == name), None)
    if not found:
        found = next((c for c in crons if c.get("command") == command), None)

    if found:
        cron_id = found.get("id")
        client.request(
            "PUT",
            "/api/crons",
            body={"id": cron_id, "name": name, "command": command, "schedule": schedule},
            token=token,
        )
        if found.get("isDisabled") in (1, True):
            client.request("PUT", "/api/crons/enable", body=[cron_id], token=token)
        return "updated", cron_id

    client.request(
        "POST",
        "/api/crons",
        body={"name": name, "command": command, "schedule": schedule},
        token=token,
    )
    # 再查一次拿 id 并确认创建成功
    found = next(
        (c for c in list_crons(client, token) if c.get("name") == name or c.get("command") == command),
        None,
    )
    if not found:
        raise QinglongError("创建定时任务接口返回成功，但任务列表中未找到，请到面板「定时任务」确认")
    if found.get("isDisabled") in (1, True) and found.get("id") is not None:
        client.request("PUT", "/api/crons/enable", body=[found["id"]], token=token)
    return "created", found.get("id")


def prompt_secret(label: str, env_name: str) -> str:
    value = os.environ.get(env_name, "").strip()
    if value:
        return value
    if not sys.stdin.isatty():
        raise QinglongError(f"缺少 {label}，请通过 --{env_name.lower().replace('_', '-')} 参数或环境变量 {env_name} 提供")
    value = getpass.getpass(f"请输入{label}（不回显）: ").strip()
    if not value:
        raise QinglongError(f"{label}不能为空")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="一键配置青龙：每日委托奖励检查环境变量 + 定时任务")
    p.add_argument("--base-url", default=os.environ.get("QL_BASE_URL", DEFAULT_BASE_URL), help="青龙面板地址")
    p.add_argument("--username", default=os.environ.get("QL_USERNAME", DEFAULT_USERNAME), help="青龙登录用户名")
    p.add_argument("--password", default="", help="青龙登录密码（不传则交互输入）")
    p.add_argument("--read-token", default="", help="Webhook Hub bettergi 会话查询 Token / 全局 READ_API_TOKEN")
    p.add_argument("--mail-pass", default="", help="163 邮箱 SMTP 授权码")
    p.add_argument("--mail-user", default="zlzzz122@163.com", help="发件邮箱")
    p.add_argument("--mail-to", default="1554764876@qq.com", help="收件邮箱，逗号分隔")
    p.add_argument("--source", default="bettergi", help="Webhook Hub 来源会话")
    p.add_argument("--keyword-daily", default="每日委托奖励", help="关键字 1")
    p.add_argument("--keyword-claimed", default="已领取", help="关键字 2")
    p.add_argument("--day-start-hour", type=int, default=4, help="业务日界小时，默认 4；0 表示自然日 0 点")
    p.add_argument("--schedule", default=DEFAULT_SCHEDULE, help="cron 表达式，默认每天 21:00")
    p.add_argument("--script-path", default=DEFAULT_SCRIPT_PATH, help="青龙中脚本路径")
    p.add_argument("--cron-name", default=DEFAULT_CRON_NAME, help="定时任务名称")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        password = args.password or prompt_secret("青龙登录密码", "QL_PASSWORD")
        read_token = args.read_token or prompt_secret("bettergi 查询 Token", "WEBHOOK_READ_TOKEN")
        mail_pass = args.mail_pass or prompt_secret("163 邮箱授权码", "XXXTUI_MAIL_PASS")

        base_url = args.base_url.rstrip("/")
        api_base = os.environ.get("WEBHOOK_API_BASE", "http://100.100.10.77:8787").rstrip("/")
        env_defs = [
            ("WEBHOOK_DATA_MODE", "api", "每日奖励检查：api 模式"),
            ("WEBHOOK_API_BASE", api_base, "Webhook Hub 地址"),
            ("WEBHOOK_READ_TOKEN", read_token, "bettergi 会话查询 Token"),
            ("WEBHOOK_SOURCE", args.source, "来源会话"),
            ("WEBHOOK_KEYWORD_DAILY", args.keyword_daily, "关键字 1"),
            ("WEBHOOK_KEYWORD_CLAIMED", args.keyword_claimed, "关键字 2"),
            ("WEBHOOK_DAY_START_HOUR", str(args.day_start_hour), "业务日界小时，默认 4"),
            ("XXXTUI_SMTP_SERVER", "smtp.163.com", "SMTP 服务器"),
            ("XXXTUI_SMTP_PORT", "465", "SMTP 端口"),
            ("XXXTUI_MAIL_FROMNAME", "1panel-ali", "发件人显示名"),
            ("XXXTUI_MAIL_USER", args.mail_user, "发件邮箱"),
            ("XXXTUI_MAIL_PASS", mail_pass, "邮箱授权码"),
            ("XXXTUI_MAIL_TO", args.mail_to, "收件邮箱"),
        ]

        client = QinglongClient(base_url)
        print(f"正在登录青龙面板 {base_url}（用户 {args.username}）...")
        token = client.login(args.username, password)
        print("登录成功，正在写入环境变量...")

        created, updated = upsert_envs(client, token, env_defs)
        print(f"环境变量完成：新建 {len(created)} 个，更新 {len(updated)} 个")
        for name, value, _remarks in env_defs:
            shown = value if name in ("WEBHOOK_DATA_MODE", "WEBHOOK_API_BASE", "WEBHOOK_SOURCE",
                                      "WEBHOOK_KEYWORD_DAILY", "WEBHOOK_KEYWORD_CLAIMED",
                                      "WEBHOOK_DAY_START_HOUR", "XXXTUI_SMTP_SERVER",
                                      "XXXTUI_SMTP_PORT", "XXXTUI_MAIL_FROMNAME", "XXXTUI_MAIL_USER",
                                      "XXXTUI_MAIL_TO") else mask(value)
            print(f"  - {name} = {shown}")

        command = f"task {args.script_path}"
        action, cron_id = upsert_cron(
            client, token, name=args.cron_name, command=command, schedule=args.schedule
        )
        action_cn = "已更新" if action == "updated" else "已创建"
        print(f"定时任务{action_cn}：{args.cron_name}（id={cron_id}）")
        print(f"  命令: {command}")
        print(f"  定时: {args.schedule}")
        print("")
        print("全部完成。请在青龙「定时任务」里点一次「运行」验证，并留意日志及测试邮件。")
        return 0
    except QinglongError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())