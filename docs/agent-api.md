# Webhook Hub Agent API 手册

> 适用版本：包含 `agent_api_keys` 表与 `/api/agent/*` 路由的版本（v1.12 起）。
> 面向对象：需要代替管理员配置 Webhook Hub 的 Agent / 插件 / 自动化脚本。
> 配套入口文档：[../AGENTS.md](../AGENTS.md)

Webhook Hub Agent API 让 Agent 用**临时 API Key** 完成以下操作：

- 查看、创建、修改、删除**会话**（接收入口、Token 模式、IP 策略、保留策略、关键字段、图片字段、请求签名等）；
- 查看、创建、修改、删除**会话定时任务**，配置 16 种**通知渠道**，发送测试通知、立即运行任务、查看运行日志；
- 只读查询消息记录。

---

## 1. 生成临时 API Key（管理员操作）

1. 管理员登录管理后台，打开 **接入密钥**：`<Base URL>/admin/agent-keys`（左侧边栏/底部「密钥」标签）。
2. 填写「用途 / 领取人」、有效期（`1～1440` 分钟，默认 60 分钟），勾选权限范围（默认全选）。
3. 点击「生成临时 Key」。完整 Key 只在生成成功的页面显示一次，格式：

```
whk_<8位十六进制前缀>_<43位 URL-safe 随机串>
```

- 服务端只保存 `key_prefix` 与 SHA-256 哈希（`key_hash`），**不保存明文**，离开页面后无法再次查看；
- 列表显示前缀、权限、状态（有效/已过期/已吊销）、过期时间、最近使用时间与来源 IP；
- 管理员可随时「吊销」，吊销或过期后使用该 Key 的请求立即返回 `401`。

> 本服务没有管理员密码登录 API；不要尝试用管理员账号密码调用接口。需要新 Key 时请让管理员在后台生成。

---

## 2. 鉴权与通用约定

| 项目 | 说明 |
| --- | --- |
| Base URL | Webhook Hub 站点地址，如 `http://<host>:8787` |
| API 前缀 | `/api/agent` |
| 鉴权方式一 | `Authorization: Bearer whk_...` |
| 鉴权方式二 | `X-API-Key: whk_...` |
| 内容类型 | `GET` 无 body；其余接口 `Content-Type: application/json`（可省略空 body） |
| 时间 | 服务端时间统一为 `Asia/Shanghai`，响应时间为 `YYYY-MM-DD HH:MM:SS` 字符串 |
| 请求体上限 | 512 KB；超出返回 `413` |

**不要把 Key 放进 URL 查询参数**（可能被访问日志记录）；请只放在请求头。

### 2.1 权限范围（scopes）

| Scope | 说明 |
| --- | --- |
| `sessions:read` | 查看会话配置与脱敏 Token / 动态当前 Token |
| `sessions:write` | 创建、修改、删除会话，轮换静态 Token |
| `tasks:read` | 查看任务列表/详情/运行日志 |
| `tasks:write` | 创建、修改、删除任务及其通知渠道 |
| `tasks:run` | `test-notify` 与 `run`（立即运行任务） |
| `messages:read` | 只读查询消息 |

### 2.2 错误响应

失败时统一返回 `{"ok": false, "error": "..."}`，可能附带更多字段：

```json
{
  "ok": false,
  "error": "missing scope: tasks:write",
  "required_scope": "tasks:write",
  "key_scopes": ["tasks:read"]
}
```

| HTTP 状态码 | 含义 |
| --- | --- |
| `400` | JSON 格式错误、未知字段、字段校验失败（`errors` 数组给出逐条原因） |
| `401` | 缺少 Key / Key 无效 / 已过期（`api key expired`）/ 已吊销（`api key revoked`） |
| `403` | Key 有效但缺少所需 scope（响应含 `required_scope` 与 `key_scopes`） |
| `404` | 会话或任务不存在 |
| `413` | 请求体超过 512 KB |
| `502` | 通知上游全部失败，或立即运行任务异常 |
| `503` | 数据库暂时不可用 |

未知字段会被严格拒绝，便于 Agent 发现自己拼错字段；响应中的 `allowed_fields` 列出允许的字段名。

---

## 3. 当前 Key 与服务元信息

### `GET /api/agent/me`

无需额外 scope。返回当前 Key 的名称、前缀、scope、剩余有效时间等：

```json
{
  "ok": true,
  "key": {
    "id": 3,
    "name": "BetterGI 插件配置",
    "key_prefix": "whk_1a2b3c4d_…",
    "scopes": ["sessions:read", "sessions:write", "tasks:read", "tasks:write"],
    "scope_labels": {"sessions:read": "查看会话配置"},
    "status": "active",
    "remaining_seconds": 1750,
    "expires_at": "2026-12-25 16:30:00",
    "created_at": "2026-12-25 15:30:00",
    "created_by": "admin",
    "last_used_at": "2026-12-25 15:35:00"
  }
}
```

### `GET /api/agent/meta`

无需额外 scope。返回当前支持的渠道、条件类型、范围类型、通知时机、状态文案与 scope 列表，适合 Agent 首次接入时读取，避免硬编码可用选项。

```json
{
  "ok": true,
  "api_prefix": "/api/agent",
  "server_time": "2026-12-25 15:35:00",
  "scopes": [{"scope": "sessions:read", "label": "查看会话配置"}],
  "channels": {
    "email": {"name": "邮箱", "secret_fields": ["smtp_password"]},
    "pushplus": {"name": "PushPlus", "secret_fields": ["token"]}
  },
  "condition_types": {"keyword": "内容包含", "field_equals": "JSON 字段等于", "field_contains": "JSON 字段包含"},
  "scope_types": {"today": "今日业务日界起", "recent": "最近 N 小时", "recent_min": "最近 N 分钟", "all": "全部历史"},
  "notify_when": {"matched": "符合条件时通知", "unmatched": "不符合条件时通知"},
  "task_status_labels": {"notified": "已通知", "skipped": "无需通知", "partial": "部分通知", "failed": "通知失败"},
  "task_trigger_labels": {"schedule": "定时触发", "manual": "手动运行"},
  "xxtui_channels": {"WX_MP": "WX_MP · 微信公众号"},
  "dynamic_rule_fields": ["algorithm", "clear_text", "date_format", "date_tz", "token_length", "window"],
  "docs": "docs/agent-api.md"
}
```

---

## 4. 会话 API（`/api/agent/sessions`）

会话是消息接收入口，对应数据库 `titles` 表。会话标识 `session` 创建后**不可修改**（定时任务通过该字符串引用会话）；如需更换请新建会话并迁移任务。

### 4.1 端点

| 方法与路径 | Scope | 说明 |
| --- | --- | --- |
| `GET /api/agent/sessions` | `sessions:read` | 列出全部会话（Token 脱敏） |
| `POST /api/agent/sessions` | `sessions:write` | 新建会话，成功返回 `201` |
| `GET /api/agent/sessions/{session}` | `sessions:read` | 查看单个会话 |
| `PATCH /api/agent/sessions/{session}` | `sessions:write` | 局部更新（`PUT` 同义） |
| `DELETE /api/agent/sessions/{session}` | `sessions:write` | 删除会话及其任务与运行日志 |
| `POST /api/agent/sessions/{session}/rotate-token` | `sessions:write` | 轮换静态 Token（接收或独立查询） |

列表响应：`{"ok": true, "count": 1, "sessions": [ ... ]}`；单个响应：`{"ok": true, "session": { ... }}`；删除响应：`{"ok": true, "deleted": "<session>"}`。

### 4.2 创建 / 更新字段

| 字段 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `session` | string | — | **创建必填**；会话标识，只能含字母、数字、`-`、`_`，最长 64 位；也接受别名 `title`。更新时禁止传入 `session`/`title`（返回 400） |
| `display_name` | string | `""` | 后台展示名称 |
| `enabled` | bool | `true` | 是否启用接收 |
| `token_mode` | string | `"static"` | `static` 静态 Token / `dynamic` 动态 Token / `off` 关闭校验 |
| `token` | string | 自动生成 | 静态 Token（≥16 位）。新建留空自动生成；更新留空、`***` 或省略表示保持原 Token |
| `rotate_token` | bool | `false` | 为 `true` 时生成新的静态 Token（不能与 `token` 同时传）；新值只在本次响应 `secret` 返回 |
| `token_in_path` | bool | `true` | 允许 `/hook/{session}/{token}` 路径携带 Token |
| `token_in_header` | bool | `false` | 允许请求头 `X-Webhook-Token` 携带 Token；`token_mode != off` 时两者至少开一个 |
| `ip_policy` | string | `"none"` | `none` / `whitelist` / `blacklist`；黑名单优先 |
| `ip_list` | string / string[] | `""` | IP 或 CIDR 列表，可传换行/逗号字符串或字符串数组；白名单至少一项 |
| `retention_mode` | string | `"global"` | `global` 跟随全局天数 / `custom` 自定义 / `forever` 永久 |
| `retention_days` | int / null | — | `null` → 跟随全局；`0` → 永久；`1~3650` → 自定义天数。只传该字段时：`0` 自动按 `forever`、`>0` 按 `custom` 处理 |
| `dynamic_rule` | object | 默认规则 | 仅动态 Token 生效，可含 `clear_text`、`date_tz`、`date_format`、`algorithm`、`token_length`、`window` |
| `display_fields` | string[] / string | `[]` | 消息关键字段，逗号/换行分隔或数组，例如 `["event","message"]` |
| `image_fields` | string[] / string | `[]` | 消息图片字段，最多 12 个；支持点路径与数组下标 |
| `signature_enabled` | bool | `false` | 是否启用入站 HMAC-SHA256 签名校验（默认关闭，兼容 BetterGI） |
| `signature_secret` | string | — | 签名密钥，16~128 位；响应中脱敏为 `"***"`；更新时省略或传 `"***"` 保持原密钥 |
| `signature_window_seconds` | int | `300` | 签名时间戳窗口，30~3600 秒 |
| `read_token_mode` | string | `"global"` | 查询 API Token 模式：`global`（仅全局 `READ_API_TOKEN`）/ `static` / `dynamic` |
| `read_token` | string | 自动生成 | 静态查询 Token（≥16 位）；留空/`***`/省略保持原值 |
| `rotate_read_token` | bool | `false` | 为 `true` 时生成新的静态查询 Token（不能与 `read_token` 同传） |
| `read_dynamic_rule` | object | 默认规则 | 查询动态 Token 规则，字段同 `dynamic_rule` |

**默认动态 Token 规则**：`HMAC-SHA256(key=Asia/Shanghai 日期 YYYYMMDD, msg=会话标识)`，小写十六进制前 32 位；可通过 `dynamic_rule` 自定义明文模板、时区、日期格式、算法、长度与容错窗口（可用字段见 `/api/agent/meta`）。

### 4.3 响应字段与脱敏规则

`session` 对象包含：`id`、`session`、`display_name`、`enabled`、`token_mode`、`token_in_path`、`token_in_header`、`ip_policy`、`ip_list`、`retention_days`、`dynamic_rule`、`display_fields`、`image_fields`、`signature_enabled`、`signature_secret`（配置时为 `"***"`）、`signature_window_seconds`、`read_token_mode`、`read_dynamic_rule`、`receive_url`、`plain_url`、`token_masked`、`read_token_masked`、`created_at`、`updated_at`。

- 静态模式：`token_masked` 为脱敏 Token，`receive_url` 中 Token 同样脱敏；
- 动态模式：额外返回 `current_token`、`token_deadline`；查询动态模式额外返回 `read_current_token`、`read_token_deadline`；
- 明文只在**创建成功**或**设置/轮换出新 Token**时通过顶层 `secret` 返回一次：

```json
{
  "ok": true,
  "session": { "id": 1, "session": "bettergi", "token_masked": "1Lar••••••••zVBc" },
  "secret": {
    "token": "<plain-static-token>",
    "receive_url": "http://<host>:8787/hook/bettergi/<plain-static-token>",
    "token_header": "X-Webhook-Token"
  }
}
```

- 若同时设置独立静态查询 Token（`read_token_mode=static`），`secret` 中还会有 `read_token` 与 `read_api_url`；
- 普通 `PATCH` 不改变 Token 时，`secret` 为 `{}`。

### 4.4 轮换 Token

```http
POST /api/agent/sessions/bettergi/rotate-token
Content-Type: application/json

{"kind": "receive"}
```

- `kind` 可省略（默认 `receive`）或为 `read`；
- `receive` 要求会话 `token_mode=static`；`read` 要求 `read_token_mode=static`，否则返回 `400`；
- 响应同更新接口：`{"ok": true, "kind": "receive", "session": {...}, "secret": {"token": "...", "receive_url": "..."}}`；
- 旧 Token 立即失效，请把新明文交给发送端。

### 4.5 示例：创建并配置会话

```bash
curl -X POST "http://<host>:8787/api/agent/sessions" \
  -H "Authorization: Bearer $WHK" \
  -H "Content-Type: application/json" \
  -d '{
    "session": "bettergi",
    "display_name": "BetterGI 通知",
    "display_fields": ["event", "message"],
    "image_fields": ["screenshot"],
    "retention_days": 30
  }'
```

```bash
# 局部更新
curl -X PATCH "http://<host>:8787/api/agent/sessions/bettergi" \
  -H "X-API-Key: $WHK" -H "Content-Type: application/json" \
  -d '{"ip_policy": "whitelist", "ip_list": ["192.168.10.0/24", "100.64.0.0/10"]}'

# 删除
curl -X DELETE "http://<host>:8787/api/agent/sessions/bettergi" \
  -H "Authorization: Bearer $WHK"
```

---

## 5. 定时任务与通知 API（`/api/agent/tasks`）

### 5.1 端点

| 方法与路径 | Scope | 说明 |
| --- | --- | --- |
| `GET /api/agent/tasks?session=<会话>` | `tasks:read` | 列出任务，可按会话过滤 |
| `POST /api/agent/tasks` | `tasks:write` | 新建任务，成功返回 `201` |
| `GET /api/agent/tasks/{id}` | `tasks:read` | 查看任务（通知密钥已脱敏） |
| `PATCH /api/agent/tasks/{id}` | `tasks:write` | 局部更新（`PUT` 同义） |
| `DELETE /api/agent/tasks/{id}` | `tasks:write` | 删除任务及其运行日志 |
| `GET /api/agent/tasks/{id}/logs` | `tasks:read` | 运行日志，支持 `status`、`page`、`per_page`（最大 100） |
| `POST /api/agent/tasks/{id}/test-notify` | `tasks:run` | 向任务所有通知渠道发送测试通知 |
| `POST /api/agent/tasks/{id}/run` | `tasks:run` | 立即运行一次任务（手动触发，写入运行日志） |

### 5.2 创建 / 更新字段

| 字段 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `session` | string | — | **创建必填**，必须是已存在的会话标识（`title` 为别名）；更新时可传以把任务移动到其它会话 |
| `name` | string | — | **创建必填**，任务名称，最多 80 字符 |
| `enabled` | bool | `true` | 是否启用定时调度（停用后仍可手动运行） |
| `cron` | string / string[] | — | **创建必填**；标准 5 段 cron（Asia/Shanghai），可传字符串或字符串数组（多行任意一行到点触发）；别名 `cron_expr` |
| `scope_type` | string | `"today"` | `today` 今日业务日界起 / `recent` 最近 N 小时 / `recent_min` 最近 N 分钟 / `all` 全部历史 |
| `day_start_hour` | int | `4` | 业务日起点小时，0~23（`scope_type=today` 使用） |
| `scope_hours` | int | `24` | 回溯小时数，1~8760（`scope_type=recent` 使用） |
| `scope_minutes` | int | `10` | 回溯分钟数，1~10080（`scope_type=recent_min` 使用） |
| `condition_logic` | string | `"all"` | 多条件组合：`all` 全部满足 / `any` 任一满足 |
| `conditions` | object[] | `[]` | 条件列表，最多 20 个有效条件。每项字段见下表 |
| `notify_when` | string | `"matched"` | `matched` 符合条件时通知 / `unmatched` 不符合条件时通知（如「未领取」提醒） |
| `notifiers` | object[] | — | **创建时至少一项**；每项 `{"type": "...", "config": {...}}`，同一任务每种渠道最多一条 |

条件对象：

| 字段 | 说明 |
| --- | --- |
| `type` | `keyword`（内容包含，默认）/ `field_equals`（JSON 字段等于）/ `field_contains`（JSON 字段包含） |
| `path` | JSON 字段路径，如 `event` 或 `data.result`（`keyword` 时忽略） |
| `value` | 要匹配的文字或比较值；`keyword` 必填，其余类型必填且 `path` 必填 |

通知渠道更新规则（`PATCH`）：

- **不传 `notifiers`**：保持原有全部渠道与配置不变；
- **传了 `notifiers`**：按传入列表作为新的渠道集合（未列出的旧渠道被移除）；同一 `type` 的旧配置会与传入 `config` 合并，传入的字段覆盖旧值，未传的字段保持旧值；
- 密钥字段在响应中为 `"***"`；更新时传 `"***"`、空字符串或省略该字段表示**沿用旧密钥**；新建渠道（或旧配置中没有该密钥）时必须提供真实值，否则校验失败；
- 非密钥字段传空字符串可清空；传未知字段或未知渠道类型返回 `400`。

### 5.3 16 种通知渠道配置

带 `*` 的为密钥字段，响应中脱敏为 `"***"`。

| `type` | 名称 | `config` 字段 |
| --- | --- | --- |
| `webhook` | Webhook | `url`（http/https 必填）、`method`（`POST` 默认 / `GET`）、`headers`（可选，`"K: V"` 多行字符串或对象）、`body_template`（可选）、`content_type`（默认 `application/json`） |
| `websocket` | WebSocket | `url`（ws/wss 必填）、`headers`（可选，同 webhook） |
| `email` | 邮箱 | `to`（收件人，必填，可多个）、`subject_prefix`、`smtp_host`（主机名如 `smtp.example.com`，必填）、`smtp_port`（默认 465）、`smtp_user`（必填）、`smtp_password`（授权码/密码，必填*）、`smtp_from_name`（默认 `Webhook Hub`） |
| `mail_gateway` | 邮件网关（飞牛 mail-gateway 中转） | `api_base`（默认 `http://host.docker.internal:18765`，即宿主机 18765 端口的 mail-gateway）、`api_key`（必填*，`mgw_` 开头的中转调用密钥）、`to`（收件人，必填，可多个用逗号分隔）、`subject_prefix`（可选）、`from`（可选，指定发件邮箱；留空由邮件网关按剩余额度自动均衡）。同一会话的多个任务建议共用一个 `api_key` |
| `pushplus` | PushPlus | `token`（必填*）、`topic`、`template`（`txt` 默认 / `html` / `markdown`） |
| `xxtui` | XXTUI（xxtui.com） | `token`（API Key，必填*）、`api_base`（默认 `https://www.xxtui.com`）、`channel`（可选：`WX_MP` / `WX_QY_ROBOT` / `DING_ROBOT` / `FEI_SHU_ROBOT` / `BARK` / `EMAIL` / `SMS_VOICE` / `CMCC_NEWMSG` / `CUSTOM_HTTP`） |
| `feishu` | 飞书机器人 | `webhook_url`（必填*）、`secret`（加签密钥，可选*） |
| `wecom` | 企业微信机器人 | `webhook_url`（必填*） |
| `dingtalk` | 钉钉机器人 | `webhook_url`（必填*）、`secret`（加签密钥，可选*） |
| `bark` | Bark | `server`（默认 `https://api.day.app`）、`key`（设备 Key，必填*）、`group` |
| `serverchan` | Server酱 | `sendkey`（必填*）、`api_base`（默认 `https://sctapi.ftqq.com`） |
| `gotify` | Gotify | `server`（必填，http/https）、`token`（必填*）、`priority`（0~10，默认 5） |
| `ntfy` | ntfy | `server`（默认 `https://ntfy.sh`）、`topic`（必填）、`token`（可选*）、`priority`（1~5，默认 3） |
| `telegram` | Telegram | `bot_token`（必填*）、`chat_id`（必填）、`api_base`（默认 `https://api.telegram.org`） |
| `discord` | Discord | `webhook_url`（必填*） |
| `onebot` | OneBot（v11 HTTP API） | `api_base`（默认 `http://127.0.0.1:3000`）、`token`（可选*）、`user_id`、`group_id`（`user_id` 与 `group_id` 至少填一个） |

任务响应中的 `notifier_summary` 为服务端生成的渠道摘要；`schedule` 给出每个 cron 的中文解读、下次运行时间、后续 5 次运行时间与间隔。

### 5.4 示例：创建带邮箱 + PushPlus 通知的每日任务

```json
{
  "session": "bettergi",
  "name": "每日委托奖励检查",
  "cron": ["0 11 * * *", "30 20 * * *"],
  "enabled": true,
  "scope_type": "today",
  "day_start_hour": 4,
  "condition_logic": "all",
  "notify_when": "unmatched",
  "conditions": [
    {"type": "keyword", "value": "每日委托奖励"},
    {"type": "keyword", "value": "已领取"}
  ],
  "notifiers": [
    {
      "type": "email",
      "config": {
        "to": "receiver@example.com",
        "subject_prefix": "[Webhook Hub] ",
        "smtp_host": "smtp.example.com",
        "smtp_port": 465,
        "smtp_user": "bot@example.com",
        "smtp_password": "<SMTP_AUTH_CODE>",
        "smtp_from_name": "Webhook Hub"
      }
    },
    {
      "type": "pushplus",
      "config": {"token": "<PUSHPLUS_TOKEN>", "template": "txt"}
    }
  ]
}
```

```bash
curl -X POST "http://<host>:8787/api/agent/tasks" \
  -H "Authorization: Bearer $WHK" -H "Content-Type: application/json" \
  -d @task.json
```

返回（节选）：

```json
{
  "ok": true,
  "task": {
    "id": 7,
    "session": "bettergi",
    "name": "每日委托奖励检查",
    "enabled": true,
    "cron": "0 11 * * *\n30 20 * * *",
    "cron_lines": ["0 11 * * *", "30 20 * * *"],
    "scope_type": "today",
    "condition_logic": "all",
    "conditions": [{"type": "keyword", "path": "", "value": "每日委托奖励"}],
    "notify_when": "unmatched",
    "notifiers": [
      {"type": "email", "name": "邮箱", "config": {"smtp_host": "smtp.example.com", "smtp_password": "***"}},
      {"type": "pushplus", "name": "PushPlus", "config": {"token": "***", "template": "txt"}}
    ],
    "last_run_at": null,
    "last_status": "",
    "last_status_label": "尚未运行",
    "schedule": {
      "details": [{"cron": "0 11 * * *", "description": "每天 11:00 运行", "next_run_at": "2026-12-26 11:00:00", "next_run_relative": "约 19 小时后"}],
      "next_run_at": "2026-12-26 11:00:00",
      "next_runs": ["2026-12-26 11:00:00", "2026-12-26 20:30:00"],
      "interval_text": "约 9 小时"
    }
  }
}
```

### 5.5 修改、测试与运行

```bash
# 只改名称与 cron；notifiers 默认保持不变
curl -X PATCH "http://<host>:8787/api/agent/tasks/7" \
  -H "Authorization: Bearer $WHK" -H "Content-Type: application/json" \
  -d '{"name": "每日奖励检查（新）", "cron": "0 12 * * *"}'

# 更新通知：传 "***" 沿用旧密钥，其它字段更新
curl -X PATCH "http://<host>:8787/api/agent/tasks/7" \
  -H "Authorization: Bearer $WHK" -H "Content-Type: application/json" \
  -d '{"notifiers": [{"type": "email", "config": {"to": "new-receiver@example.com", "smtp_password": "***"}}]}'

# 测试通知（scope: tasks:run）
curl -X POST "http://<host>:8787/api/agent/tasks/7/test-notify" -H "Authorization: Bearer $WHK"
# → {"ok":true,"task_id":7,"sent":2,"failures":[],"all_ok":true}
# 全部失败/无渠道时返回 502：{"ok":false,"error":"...","sent":0,"failures":["..."]}

# 立即运行（scope: tasks:run）
curl -X POST "http://<host>:8787/api/agent/tasks/7/run" -H "Authorization: Bearer $WHK"
# → {"ok":true,"task_id":7,"result":{"status":"notified","message":"已通知 2 个渠道（命中 0 条消息）","matched":false,"notified":2}}
```

立即运行响应中的 `result.status` 取值：`notified`（已通知）、`skipped`（无需通知）、`partial`（部分渠道失败）、`failed`（失败）。`result.message` 为说明文本。

运行日志：

```bash
curl "http://<host>:8787/api/agent/tasks/7/logs?status=notified&page=1&per_page=20" \
  -H "Authorization: Bearer $WHK"
```

```json
{
  "ok": true,
  "task_id": 7,
  "page": 1,
  "per_page": 20,
  "pages": 1,
  "total": 1,
  "logs": [
    {
      "id": 12,
      "task_id": 7,
      "ran_at": "2026-12-25 15:40:00",
      "status": "notified",
      "status_label": "已通知",
      "message": "已通知 2 个渠道（命中 1 条消息）",
      "trigger": "manual",
      "trigger_label": "手动运行"
    }
  ]
}
```

`status` 过滤支持 `notified` / `skipped` / `partial` / `failed`；每个任务保留最近 300 条日志。

---

## 6. 消息只读查询（`/api/agent/messages`）

需要 `messages:read`。与公开只读查询 API `GET /api/messages` 返回内容一致，但鉴权使用临时 Key，不依赖全局 `READ_API_TOKEN` / 会话独立查询 Token。

| 查询参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `source` | string | 全部 | 会话标识 |
| `since` | ISO 时间 | — | 起始接收时间（含），例如 `2026-12-18T04:00:00` 或带时区的 ISO 时间 |
| `until` | ISO 时间 | — | 结束接收时间（含） |
| `keyword` | string | — | 内容关键字（匹配已解码 `\uXXXX` 的检索文本） |
| `limit` | int | `100` | 1~500 |

```bash
curl "http://<host>:8787/api/agent/messages?source=bettergi&since=2026-12-18T04:00:00&keyword=%E5%B7%B2%E9%A2%86%E5%8F%96&limit=20" \
  -H "Authorization: Bearer $WHK"
```

```json
{
  "ok": true,
  "count": 1,
  "messages": [
    {
      "id": 101,
      "source": "bettergi",
      "received_at": "2026-12-25 15:30:00",
      "method": "POST",
      "content_type": "application/json",
      "remote_ip": "127.0.0.1",
      "body": "{\"message\":\"已领取奖励\"}",
      "text_content": "已领取奖励"
    }
  ]
}
```

---

## 7. Python 调用示例（仅标准库）

```python
import json
import urllib.request

BASE = "http://<host>:8787"
KEY = "<管理员生成的临时 Key>"

def api(method: str, path: str, payload: dict | None = None):
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        BASE + "/api/agent" + path,
        data=data,
        method=method,
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))

# 1) 查看权限与当前 Key
print(api("GET", "/me")["key"]["scopes"])

# 2) 创建会话（保存返回的 secret.token / secret.receive_url，只返回一次）
created = api("POST", "/sessions", {
    "session": "bettergi",
    "display_name": "BetterGI 通知",
    "display_fields": ["event", "message"],
})
print("接收 URL:", created["secret"]["receive_url"])

# 3) 配置任务：每日 11 点检查“每日委托奖励 + 已领取”，未命中时通知
task = api("POST", "/tasks", {
    "session": "bettergi",
    "name": "每日委托奖励检查",
    "cron": "0 11 * * *",
    "scope_type": "today",
    "day_start_hour": 4,
    "notify_when": "unmatched",
    "conditions": [
        {"type": "keyword", "value": "每日委托奖励"},
        {"type": "keyword", "value": "已领取"},
    ],
    "notifiers": [
        {"type": "pushplus", "config": {"token": "<PUSHPLUS_TOKEN>", "template": "txt"}},
    ],
})["task"]

# 4) 测试通知与立即运行
print(api("POST", f"/tasks/{task['id']}/test-notify"))
print(api("POST", f"/tasks/{task['id']}/run"))
```

---

## 8. 安全与实现说明

- **临时 Key**：默认有效期 60 分钟，最长 24 小时（1440 分钟）；数据库表 `agent_api_keys` 只保存 `key_hash = SHA-256(key)` 与前 8 位前缀；请求校验使用哈希等值查询，不保存明文。
- **最小权限**：按任务申请 scope；只读 Agent 不要授予 `sessions:write` / `tasks:write`。
- **脱敏**：会话静态 Token、签名密钥、查询 Token，以及任务通知渠道中的 SMTP 授权码、各类 Token、机器人 Webhook 地址、Bark Key、SendKey 在查询/更新响应中均显示为 `"***"`；明文只在创建/轮换时出现一次。
- **立即运行与测试通知**都会真实向通知渠道发送请求，可能产生外部消息；请先用 `test-notify` 验证配置。
- **删除操作不可恢复**：删除会话会级联删除该会话的全部定时任务与运行日志；删除任务会删除其运行日志。消息记录不随会话删除而删除（按保留策略清理）。
- **修改会话标识**：不支持通过 API 重命名会话（`session` / `title` 字段在更新时会被拒绝），避免破坏定时任务的字符串引用。
- **新表自动创建**：部署新版后服务启动时 `Store.ensure_schema()` 会执行 `CREATE TABLE IF NOT EXISTS agent_api_keys`；不需要手工执行 SQL。数据库账号仍需该库的 SELECT/INSERT/UPDATE/DELETE 权限。