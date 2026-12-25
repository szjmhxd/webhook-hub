# AGENTS.md — Webhook Hub Agent 接入与开发约定

本文件给两类 Agent 使用：

1. **来配置 Webhook Hub 的 Agent / 插件**：通过临时 API Key 调用 `/api/agent`，管理会话、定时任务、通知渠道并读取消息。完整接口手册见 [docs/agent-api.md](docs/agent-api.md)。
2. **在本仓库写代码的 Agent**：修改前后遵守本地开发、测试与提交约定。

---

## 一、给外部 Agent 的接入入口

### 1. 先拿到临时 Key（必须由管理员在后台生成）

Webhook Hub **不提供管理员密码登录 API**。需要管理员登录管理后台，在 **接入密钥** 页面（`/admin/agent-keys`）生成临时 Key：

- 填写用途 / 领取人、有效期（1～1440 分钟，默认 60），勾选所需权限范围；
- 完整 Key 只在生成成功时显示一次，形如 `whk_<8位hex>_<随机串>`；数据库只保存 SHA-256 哈希；
- 过期自动失效，管理员可随时吊销。

Agent 侧只保存本次任务使用的 Key，**不要写入仓库、代码、URL 查询参数、日志或聊天公开记录**。

### 2. 调用约定

- **Base URL**：Webhook Hub 的站点地址，例如 `http://<WEBHOOK_HUB_HOST>:8787`（NAS 上通常为 `http://100.100.10.77:8787`，按实际网络可达地址填写）。
- **API 前缀**：`/api/agent`
- **鉴权请求头**（二选一）：
  - `Authorization: Bearer whk_...`
  - `X-API-Key: whk_...`
- **请求/响应格式**：除 `GET` 外，请求体为 JSON；成功响应含 `"ok": true`，失败响应为 `{"ok": false, "error": "...", ...}`。校验失败时还有 `"errors": ["..."]`。
- **状态码**：缺失/无效/过期/已吊销 Key → `401`；权限范围不足 → `403`；参数错误 → `400`；不存在 → `404`；请求体过大 → `413`；数据库/通知上游异常 → `502`/`503`。

### 3. 权限范围（scopes）

按最小权限申请，管理员在生成临时 Key 时勾选：

| Scope | 能力 |
| --- | --- |
| `sessions:read` | 查看会话配置（Token 已脱敏） |
| `sessions:write` | 创建 / 修改 / 删除会话、轮换会话 Token |
| `tasks:read` | 查看定时任务、运行日志 |
| `tasks:write` | 创建 / 修改 / 删除定时任务及任务内通知渠道 |
| `tasks:run` | 测试通知、立即运行任务 |
| `messages:read` | 只读查询消息记录 |

### 4. 常用流程（最小闭环）

先读 `GET /api/agent/meta` 获取当前支持的渠道、条件类型、范围类型与 scope 列表。

1. **创建会话**：`POST /api/agent/sessions`
   - 示例：`{"session":"bettergi","display_name":"BetterGI 通知","display_fields":["event","message"],"retention_days":30}`
   - 静态 Token 留空会自动生成；**创建响应里的 `secret.token` 与 `secret.receive_url` 只返回一次**，需要交给发送端保存。之后查询只返回脱敏值。
2. **创建定时任务与通知渠道**：`POST /api/agent/tasks`
   - `session` 必须是已存在的会话标识；`cron` 可传单个字符串或字符串数组（5 段标准 cron，Asia/Shanghai）；至少配置一个 `notifiers` 渠道。
   - 通知渠道的密钥字段（SMTP 授权码、Bot Token、机器人 Webhook 地址等）在响应中统一脱敏为 `"***"`；修改时传 `"***"`、留空或省略该字段表示沿用旧值。
3. **验证**：
   - `POST /api/agent/tasks/{id}/test-notify` 发送测试通知（需要 `tasks:run`）；
   - `POST /api/agent/tasks/{id}/run` 立即运行一次任务并写入运行日志；
   - `GET /api/agent/tasks/{id}/logs` 查看运行日志；
   - `GET /api/agent/messages?source=<会话>&keyword=<词>&since=<ISO 时间>` 查询消息（需要 `messages:read`）。
4. **轮换 / 清理**：
   - `POST /api/agent/sessions/{session}/rotate-token`，body `{"kind":"receive"}`（默认）或 `{"kind":"read"}`；仅静态模式可用，新明文只在本次响应出现。
   - 删除会话会级联删除该会话的定时任务和运行日志；删除任务会删除其运行日志。

> 精确字段、16 种通知渠道配置、响应示例与 Python/curl 示例，全部以 [docs/agent-api.md](docs/agent-api.md) 为准。不要凭猜测传字段——API 会拒绝未知字段并在错误里返回 `allowed_fields`。

### 5. 最小调用示例（已实测）

以下流程已在 NAS 实例上用临时 Key 验证通过：`/me`、`/meta`、会话/任务/消息查询，以及临时会话与任务的创建、修改、日志查询、删除均返回预期状态码（201/200）。把 Key 放在环境变量里，不要写进命令历史或文档：

```bash
export WHK='whk_<管理员生成的临时 Key>'
export BASE='http://100.100.10.77:8787'

# 1. 验证 Key、范围与剩余有效期
curl -s "$BASE/api/agent/me" -H "Authorization: Bearer $WHK"

# 2. 读取可用渠道/条件/范围/通知时机
curl -s "$BASE/api/agent/meta" -H "Authorization: Bearer $WHK"

# 3. 新建会话（secret.token / secret.receive_url 只在本次响应返回一次）
curl -s -X POST "$BASE/api/agent/sessions" \
  -H "Authorization: Bearer $WHK" -H "Content-Type: application/json" \
  -d '{"session":"my-plugin","display_name":"我的插件","display_fields":["event","message"]}'

# 4. 新建任务：每天 9 点检查消息是否包含 hello，通知到 Webhook
curl -s -X POST "$BASE/api/agent/tasks" \
  -H "Authorization: Bearer $WHK" -H "Content-Type: application/json" \
  -d '{
    "session": "my-plugin",
    "name": "我的插件任务",
    "cron": "0 9 * * *",
    "conditions": [{"type": "keyword", "value": "hello"}],
    "notifiers": [{"type": "webhook", "config": {"url": "http://<通知接收端>/hook", "method": "POST"}}]
  }'

# 5. 验证与排查（把 {id} 换成上一步返回的 task.id）
curl -s -X POST "$BASE/api/agent/tasks/{id}/test-notify" -H "Authorization: Bearer $WHK"
curl -s -X POST "$BASE/api/agent/tasks/{id}/run" -H "Authorization: Bearer $WHK"
curl -s "$BASE/api/agent/tasks/{id}/logs" -H "Authorization: Bearer $WHK"

# 6. 查询消息
curl -s "$BASE/api/agent/messages?source=my-plugin&keyword=hello&limit=20" \
  -H "Authorization: Bearer $WHK"

# 7. 清理不再需要的资源（删除不可恢复）
curl -s -X DELETE "$BASE/api/agent/tasks/{id}" -H "Authorization: Bearer $WHK"
curl -s -X DELETE "$BASE/api/agent/sessions/my-plugin" -H "Authorization: Bearer $WHK"
```

- 冒烟测试请使用独立会话名与独立任务，验证后按第 7 步删除；不要对生产会话、任务做创建/删除。
- `test-notify` 与 `run` 会真实向通知渠道发送请求；先确认 Webhook 地址可访问。
- `PATCH` 任务时省略 `notifiers` 会保持原通知配置；传了则按新列表替换渠道集合。

### 6. 安全与兼容注意

- 临时 Key 有有效期：长时间运行的 Agent 应请求管理员重新签发，不要复用过期 Key。
- BetterGI 等只能填写静态 URL 的发送端使用**会话静态 Token 的接收 URL**，不要给它们开启入站 HMAC 签名（默认关闭）。
- 新临时 Key 需要服务完成一次新版本启动并自动建表 `agent_api_keys` 后才可用；首次升级后管理员可先在 `/admin/agent-keys` 生成测试 Key，再访问 `GET /api/agent/me` 验证。
- 通知渠道 `email` 的 SMTP 参数、`webhook` 的自定义头与模板等保存在任务自身；不要把真实密钥写进示例、Issue 或提交记录。

---

## 二、给本仓库开发 Agent 的约定

### 项目速览

- 技术栈：Python 3.12 + FastAPI + Jinja2 + MySQL（PyMySQL / DBUtils）+ 原生 CSS/JS；无前端构建步骤。
- 入口：`app/main.py`（`create_app(settings, store)` 便于测试注入）；SQL 表结构在 `sql/schema.sql`，启动时 `Store.ensure_schema()` 自动执行 `CREATE TABLE IF NOT EXISTS` 并为旧库补列。
- 关键模块：
  - `app/routes/hook.py`：`POST /hook/<session>[/<token>]` 接收消息；
  - `app/routes/admin.py`：`/admin` 消息与会话管理；
  - `app/routes/automation.py`：`/admin/tasks` 定时任务管理；
  - `app/routes/api.py`：`GET /api/messages` 只读查询；
  - `app/routes/agent_keys.py`：`/admin/agent-keys` 临时 Key 管理页面；
  - `app/routes/agent_api.py`：`/api/agent/*` Agent 操作 API（复用 `admin._parse_and_validate_title`、`automation._parse_and_validate_task` 等校验）；
  - `app/agent_auth.py`：临时 Key 生成（`whk_<prefix>_<secret>`）、SHA-256 哈希、scope 校验；
  - `app/task_engine.py`：cron 调度、条件判断、16 种通知渠道与重试；
  - `app/templates/`、`app/static/app.css`、`app/static/app.js`：Apple HIG 风格后台页面与交互。
- 文档：`README.md`（部署、配置、使用流程）、`docs/对话记录.md`（版本演进与踩坑）、`docs/agent-api.md`（Agent API 手册）。

### 本地开发与检查

```powershell
Set-Location "E:\learn\webhook服务"
.\.venv\Scripts\python.exe -m pytest -q
```

- 当前基线：**110 passed**（新增测试在 `tests/test_agent_api.py`）。
- 前端样式改动必须遵循 `apple-design-skill`（`C:\Users\szjm\.agents\skills\apple-design\SKILL.md` 及 references），改完运行对比度检查：
  `node "C:\Users\szjm\.agents\skills\apple-design\scripts\contrast.mjs" "app\static\app.css" --tokens "C:\Users\szjm\.agents\skills\apple-design\references\tokens.md"`
- 不要在模板/接口/文档中写入真实 Token、密码、个人邮箱或内网敏感配置；测试用假数据。

### 提交与部署

- 每个独立小改动立即单独 `git commit`，提交信息使用 Conventional Commits（`feat/fix/docs/style/refactor/chore/test`）+ 中文简述；提交前跑测试；不提交 `dist/`、`data/`。
- 推送失败先尝试代理或 `gh` 工具；远端 `main` 推送后 GitHub Actions 构建 GHCR 镜像，NAS 的 `watchtower` 容器每 5 分钟自动拉取并重启 `webhook-hub`。
- 上线验证：`curl http://<NAS IP>:8787/api/health` 的 `version` 应变为最新短 commit；`agent_api_keys` 表由启动时的 `ensure_schema` 自动创建。
- 新增数据库字段时：同时更新 `sql/schema.sql` 与 `Store.ensure_schema()` 中的旧库 `ALTER` 逻辑；`tests/test_db_sql.py` 会检查 schema 文件。
- 新增 Agent API 字段时：同步更新 `docs/agent-api.md`、`AGENTS.md`（如流程变化）和 `tests/test_agent_api.py`。

### 已知限制

- 后台单实例运行；定时任务调度、登录限流与 HMAC 防重放均为进程内状态。
- 会话标识 `session`（数据库 `titles.title`）不可通过 API 改名，因为定时任务通过字符串引用会话；需要新标识时请新建会话并迁移任务。
- 动态 Token 模式下无法轮换接收 Token；`rotate-token` 仅支持静态模式。