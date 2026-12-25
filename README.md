# Webhook Hub

自建 Webhook 接收服务：接收任意来源的 HTTP 通知，按「会话」独立校验 Token（关闭 / 静态 / 动态）、可选入站 HMAC 签名与 IP 黑白名单，原样落库 MySQL，并提供 Web 管理页面、只读查询 API 与给其他 Agent 使用的临时 Key 操作 API（配置会话、定时任务、通知与查询消息）。

需求文档：[webhook服务需求文档.md](./webhook服务需求文档.md)  
Agent 接入入口：[AGENTS.md](./AGENTS.md) · 完整 API 手册：[docs/agent-api.md](./docs/agent-api.md)

## 界面截图

> 截图为真实管理后台（通过 ego 浏览器截取），展示前已对 IP、Token、邮箱与授权码做脱敏处理。

| 消息列表：关键字段、缩略图与筛选 | 消息详情：关键字段与内嵌图片 |
| --- | --- |
| ![消息列表](docs/images/admin-messages.png) | ![消息详情](docs/images/admin-message-detail.png) |

| 会话管理：Token 脱敏、关键字段与图片字段 | 定时任务：多行 cron、条件与最近运行状态 |
| --- | --- |
| ![会话管理](docs/images/admin-session-config.png) | ![定时任务](docs/images/admin-task-list.png) |

| 通知渠道：按任务独立配置与 SMTP 表单 | 运行日志：状态筛选与每次运行记录 |
| --- | --- |
| ![通知渠道](docs/images/admin-task-channels.png) | ![运行日志](docs/images/admin-task-logs.png) |

## 功能

- **Webhook 接收**：`POST /hook/<会话>` 或 `POST /hook/<会话>/<token>`，任意 JSON / 表单 / 纯文本 body 原样保存；超过大小上限返回 413；写库失败返回 5xx。
- **会话级独立配置**（Web 页面管理，保存即生效，无需改代码/重启）：
  - Token 校验模式：`关闭` / `静态`（≥32 位随机串，可生成/轮换）/ `动态`
  - Token 传递方式：URL 路径 / `X-Webhook-Token` 请求头（可同时允许）
  - 动态 Token 规则：默认 **HMAC-SHA256(密钥 = UTC+8 日期 YYYYMMDD, 明文 = 会话)**，小写十六进制取前 32 位，每天 00:00（Asia/Shanghai）更换；可按会话配置明文、时区、日期格式（天/小时/分钟）、算法、输出长度、容错窗口
  - IP 黑白名单：单 IP 与 CIDR 网段；黑名单优先拒绝；默认信任 `X-Forwarded-For` 第一跳 / `X-Real-IP` / TCP 直连 IP
  - 可选请求签名：每个会话可单独开启 HMAC-SHA256 入站签名校验（`X-Webhook-Timestamp` + `X-Webhook-Signature`，默认窗口 300 秒，进程内防重放）；默认关闭，完全沿用路径 Token 模式，兼容无法自定义请求头的 BetterGI
- **Web 管理后台**（账号密码登录 + CSRF 保护 + 连续失败限流锁定）：消息分页列表、按来源/时间/关键字筛选、「今天 4 点后」等快捷范围、**首页默认筛选**（可设置默认只显示某个会话/关键字/时间范围，访问 `/admin` 无筛选参数时自动套用；筛选栏「重置」可临时查看全部）、手动刷新与自动定时刷新（5 秒 / 10 秒 / 30 秒 / 1 分钟 / 5 分钟可调，偏好记在浏览器本地；编辑筛选或标签页不可见时自动暂停；自动刷新只拉取 `?fragment=1` 的消息列表片段做局部替换，不会整页 reload 关闭「首页默认筛选」弹层或丢失滚动位置）、详情查看、删除、清理过期消息；会话管理（新增/编辑/停用/删除、脱敏展示 Token、动态 Token 倒计时；每张会话卡片可直接跳转到该会话的「查看消息」和「定时任务」）。
- **消息展示**：每个会话可配置「关键字段」（逗号分隔，支持 `data.title` 这类点路径），消息列表与详情页突出展示这些字段的值；还可配置「图片字段」（逗号分隔，最多 12 个，支持多个字段，每个字段可以是单张图片、图片数组或嵌套对象），多个字段的多张图片会按顺序一起在列表显示缩略图、详情页显示原图，自动识别 `data:image/...;base64` 前缀与裸 base64（JPEG/PNG/GIF/WEBP）；图片字段留空时仍自动扫描整条消息中的内嵌图片，原始内容中省略 base64。
- **只读查询 API**：`GET /api/messages`（供青龙定时脚本使用，也可用只读 MySQL 账号直连）。鉴权支持全局 `READ_API_TOKEN`（可查所有会话），也支持每个会话在编辑页单独设置「查询 API Token」：仅全局 Token / 独立静态 / 独立动态（默认规则同动态接收 Token：明文=会话标识，密钥=UTC+8 日期 YYYYMMDD，HMAC-SHA256 前 32 位，规则可调）；会话独立 Token 只能查询带 `source=<该会话标识>` 的请求。「仅全局 Token」不会使用接收消息的 Token，全局 `READ_API_TOKEN` 未配置时无法查询。
- **Agent 临时 Key 与操作 API**：管理后台新增「接入密钥」页（`/admin/agent-keys`），管理员可为其他 Agent / 插件生成带有效期（1～1440 分钟，默认 60）和权限范围（`sessions:read/write`、`tasks:read/write/run`、`messages:read`）的临时 Key；完整 Key 只在生成时显示一次，服务端只存 SHA-256 哈希，支持随时吊销。Agent 用 `Authorization: Bearer whk_...`（或 `X-API-Key`）调用 `/api/agent/*`，即可创建/修改/删除会话与静态 Token 轮换、配置会话定时任务与 16 种通知渠道（密钥响应统一脱敏为 `***`，更新传 `***`/留空沿用旧值）、发送测试通知、立即运行任务、查看运行日志、只读查询消息；`GET /api/agent/me` 与 `/api/agent/meta` 用于自检与发现能力。完整字段与示例见 [docs/agent-api.md](./docs/agent-api.md)。
- **会话定时任务**：每个会话可创建多条定时任务，每条可写多行 5 段 cron（按 Asia/Shanghai 解释，同一分钟只触发一次）；可配置查询范围（今日业务日界起 / 最近 N 小时 / 最近 N 分钟 / 全部历史）、判断条件（内容包含、JSON 字段等于/包含，条件全部/任一满足，且兼容 `\uXXXX` 转义中文）、通知时机（符合条件时通知 / 不符合条件时通知）。任务列表与表单按「每个 cron 一行」展示中文解读与**该行的下次运行时间**，整条任务用一个可折叠 `<details>` 展示**后续 5 次运行时间**与相邻两次的大致间隔；支持立即运行、启停、编辑、删除，并记录最近运行状态与说明；每个任务可查看「运行日志」（每次定时触发/手动运行的触发方式、状态与结果说明，支持按状态筛选和分页，每个任务保留最近 300 条）。
- **任务独立通知渠道**：每个会话的每条定时任务单独配置通知渠道，可多选：Webhook（POST JSON 或 GET，支持自定义请求头与请求体模板）、WebSocket（向目标 WS 地址发送 JSON）、邮箱（任务内独立填写 SMTP 服务器、端口、账号、授权码与发件人显示名）、邮件网关（飞牛 mail-gateway 中转：填中转地址与 `mgw_` 调用密钥，由中转站用 163/QQ 等授权码池发信并自动均衡，同一会话的任务共用一个密钥）、飞书机器人（支持加签）、企业微信机器人、钉钉机器人（支持加签）、Bark、Server酱（Turbo / Server酱³）、Gotify、ntfy、PushPlus、XXTUI（xxtui.com）、Telegram、Discord、OneBot（OneBot v11 HTTP API，适配 NapCat / LLOneBot 等）。同一任务多个渠道**并发发送**，单渠道失败按 `NOTIFY_RETRY_ATTEMPTS` 指数退避重试并记录每次尝试耗时；每个任务可点「测试通知」验证；Token/授权码/机器人 Webhook 地址在列表中脱敏，编辑时留空不修改。
- **搜索与性能**：`messages` 表新增 `search_text` 列（启动时自动回填历史消息）：解码 JSON `\uXXXX` 转义并省略内嵌图片 base64，关键字筛选只需对该列做一次 `LIKE`，不再扫描 `LONGTEXT body` 与多组转义模式。
- **自动清理**：每个会话可单独设置消息保留天数（跟随全局默认 30 天 / 自定义 1~3650 天 / 永久保留）；后台每小时检查一次，也可在「消息」页手动触发；会话删除后的残留消息按全局天数清理。
- **日志脱敏**：访问日志中 `/hook/<会话>/<token>` 的 token 显示为 `***`；静态 Token 不在页面与日志中明文回显。

## 目录结构

```
app/
  main.py            FastAPI 入口、访问日志脱敏、定时清理
  config.py          环境变量配置
  db.py              MySQL 连接池与数据访问（messages / titles / session_tasks）
  task_engine.py     定时任务 cron 调度、条件判断、多渠道通知发送
  security.py        静态/动态 Token 计算与校验、可选入站 HMAC 签名与防重放
  ip_policy.py       IP 黑白名单与客户端 IP 解析
  message_view.py    消息 JSON 关键字段与内嵌图片解析
  web_auth.py        管理后台会话 Cookie、CSRF、登录失败限流
  agent_auth.py      Agent 临时 Key 生成/哈希/scope 校验
  routes/hook.py     POST /hook/...
  routes/admin.py    /admin 管理后台
  routes/automation.py /admin/tasks 管理后台
  routes/api.py      GET /api/messages
  routes/agent_keys.py /admin/agent-keys 临时 Key 管理
  routes/agent_api.py  /api/agent/* Agent 操作 API
  templates/         Jinja2 页面（Apple HIG 风格）
  static/            app.css / app.js
scripts/             运维脚本（MySQL 备份、watchtower 更新诊断）
sql/schema.sql       表结构（启动时也会自动 CREATE TABLE IF NOT EXISTS）
AGENTS.md            Agent 接入与仓库开发约定入口
docs/agent-api.md    Agent 操作 API 完整手册
docs/对话记录.md     开发对话存档、版本演进、关键决策与踩坑记录
docs/images/         管理后台界面截图（已脱敏）
qinglong/            青龙每日奖励检查脚本（可选，网页定时任务已内置同类能力）
tests/               pytest 自动化测试（110 项）
```

## 快速开始（NAS / Docker）

### 1. 准备 MySQL（在 NAS 的 MySQL 容器中执行）

```sql
CREATE DATABASE IF NOT EXISTS webhook_hub DEFAULT CHARSET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS 'webhook_app'@'%' IDENTIFIED BY '替换为强密码';
GRANT SELECT, INSERT, UPDATE, DELETE ON webhook_hub.* TO 'webhook_app'@'%';
-- 青龙直连 MySQL 时用的只读账号（可选）
CREATE USER IF NOT EXISTS 'webhook_ro'@'%' IDENTIFIED BY '替换为只读密码';
GRANT SELECT ON webhook_hub.messages TO 'webhook_ro'@'%';
FLUSH PRIVILEGES;
```

### 2. 配置 `.env`

```bash
cp .env.example .env
```

必填项：`MYSQL_HOST`、`MYSQL_USER`、`MYSQL_PASSWORD`、`MYSQL_DATABASE`、`ADMIN_PASSWORD`、`SESSION_SECRET`（用 `openssl rand -hex 32` 生成）。  
如果 Webhook Hub 与 MySQL 在同一 Docker 网络，把 `MYSQL_HOST` 改成 MySQL 容器名，并在 `docker-compose.yml` 里放开 `networks` 注释加入该网络；若 MySQL 在宿主机上，用默认 `host.docker.internal`。

### 3. 启动（含 watchtower 自动更新）

镜像由 GitHub Actions 构建并推送到 GHCR（`ghcr.io/szjmhxd/webhook-hub`）。当前包为公开，匿名即可拉取，无需登录；若以后改为私有，先 `docker login ghcr.io`（Classic PAT 只勾 `read:packages`）并用 `ls -ld /root/.docker/config.json` 确认是文件，再取消 compose 里该挂载注释。

```bash
docker compose pull
docker compose up -d
docker compose logs -f webhook-hub
```

启动后：
- 健康检查：`http://<NAS IP>:8787/api/health` → `{"ok":true,"version":"<短commit>","db":true}`（`/healthz` 同）
- 管理后台：`http://<NAS IP>:8787/admin`（用 `ADMIN_USERNAME` / `ADMIN_PASSWORD` 登录，页脚显示当前运行版本）

## 自动更新（git push → 自动构建 → NAS 自动上线）

参考 [从 git push 到自动上线](https://szjmhxd.github.io/posts/b7f3c9d2/) 的流水线：

```
本地 git push main
  → GitHub Actions（.github/workflows/build-and-push.yml）buildx 构建并推 GHCR
  → 服务器 watchtower 每 5 分钟轮询
  → 发现 ghcr.io/szjmhxd/webhook-hub:latest 新镜像 → 拉取 → 只重启带 watchtower.enable label 的 webhook-hub
```

**日常更新**：`git push` 后约 1 分钟镜像构建完成，最多 5 分钟 NAS 自动拉新重启。等不及时手动触发一轮：

```bash
docker exec webhook-hub-watchtower /watchtower --run-once
curl -s http://127.0.0.1:8787/api/health   # version 变为新短 commit 即上线成功
```

**踩坑速查**：

| 症状 | 根因 | 解法 |
|---|---|---|
| `docker pull` 401 | GHCR 包被设为私有 | 服务器 `docker login ghcr.io`（PAT 只勾 `read:packages`），启用 compose 中 config.json 挂载 |
| watchtower 崩溃循环：`client version 1.25 is too old` | 新 daemon 最低 API 1.44，watchtower 客户端太老 | compose 已带 `DOCKER_API_VERSION=1.44` |
| watchtower 崩溃循环：读配置失败 | 挂载源路径不存在，Docker 建成了目录 | 若改用私有包，先 `ls -ld /root/.docker/config.json` 确认是文件 |
| Actions 推镜像 403 | 仓库 Workflow 默认权限为 read | 仓库 Settings → Actions → General → Workflow permissions 选 Read and write（本仓库已设置） |

**如何判断 watchtower 是「连不上 GitHub」还是「GitHub 没有新更新」？**

在 NAS 的部署目录（`/vol1/1000/docker/webhook`）执行诊断脚本，它会一次给出本地/远端 digest、watchtower 日志关键行和结论：

```bash
chmod +x scripts/check_update.sh
EXPECTED_VERSION=$(git rev-parse --short HEAD 2>/dev/null || true) ./scripts/check_update.sh
```

也可以手动按三步判断：

1. **先看网络通不通**：`curl -sS -o /dev/null -w '%{http_code}\n' --max-time 10 https://ghcr.io/v2/`，返回 `401` 或 `200` 说明 GitHub/GHCR 可达；超时、`000`、DNS 报错说明连不上（检查 NAS 的 DNS、代理、容器网络）。
2. **比较本地与远端 digest**：
   - 本地：`docker image inspect ghcr.io/szjmhxd/webhook-hub:latest --format '{{index .RepoDigests 0}}'`
   - 远端：向 GHCR 要 manifest 的 `Docker-Content-Digest`（脚本已封装，`curl -I` 带匿名 token 即可看到；或 `docker manifest inspect ghcr.io/szjmhxd/webhook-hub:latest` 确认 tag 存在）
   - 两边 digest **相同** = GitHub 上没有新镜像（再看 GitHub Actions 是否构建成功、是否推送了 `latest`）；**不同** = 远端有新镜像但本地没更新，问题在 watchtower 拉取/重启环节。
3. **看 watchtower 日志**：`docker logs webhook-hub-watchtower --tail=200`。出现 `No new images found` 表示网络和鉴权正常且远端没有新 digest；出现 `timeout`、`dial tcp`、`no such host`、`connection refused`、`TLS`、`401/403 denied` 才是连不上或鉴权失败。若日志显示 `Found new image` 后停在 `Stopping/Creating` 之后，检查 `/api/health` 的 `version` 是否变成新短 commit。

**镜像标签**：`latest`（watchtower 使用）、`main`（分支）、裸短 commit（如 `b518c05`，回溯用）。构建时短 commit 通过 `BUILD_VERSION` 注入，`/api/health` 与页面页脚可见。本地调试可直接 `docker build --build-arg BUILD_VERSION=dev -t webhook-hub:dev .`。

## 配置项（环境变量）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `APP_PORT` | `8787` | 容器内监听端口（需与 compose 中 `8787:8787` 容器侧一致，通常不改） |
| `LOG_LEVEL` | `INFO` | 日志级别 |
| `MYSQL_HOST` | `host.docker.internal` | MySQL 地址 |
| `MYSQL_PORT` | `3306` | MySQL 端口 |
| `MYSQL_USER` | `webhook_app` | MySQL 账号（需该库 SELECT/INSERT/UPDATE/DELETE） |
| `MYSQL_PASSWORD` | — | MySQL 密码（必填） |
| `MYSQL_DATABASE` | `webhook_hub` | 数据库名 |
| `ADMIN_USERNAME` | `admin` | 管理后台账号 |
| `ADMIN_PASSWORD` | — | 管理后台密码（必填） |
| `SESSION_SECRET` | — | 会话 Cookie 签名密钥（必填，≥16 位随机串） |
| `SESSION_MAX_AGE` | `43200` | 登录会话有效期（秒） |
| `LOGIN_MAX_ATTEMPTS` | `5` | 同一来源 IP 连续登录失败多少次后临时锁定（1~50） |
| `LOGIN_LOCK_SECONDS` | `300` | 登录锁定时长（秒，10~86400） |
| `COOKIE_SECURE` | `false` | HTTPS 部署设为 `true`，会话 Cookie 仅允许 HTTPS 携带；纯 HTTP 直连保持 `false` |
| `READ_API_TOKEN` | 空 | 全局只读查询 API 的 Token（可查所有来源）；留空则全局通道关闭，仍可使用会话独立查询 Token |
| `MAX_BODY_MB` | `2` | body 大小上限（MB，1~5） |
| `TRUST_PROXY_HEADERS` | `true` | 是否信任 `X-Forwarded-For` / `X-Real-IP`（局域网有代理时保持 true） |
| `RETENTION_DAYS` | `30` | 默认保留天数（未单独设置保留规则的会话/已删除会话的残留消息使用） |
| `CLEANUP_INTERVAL_SECONDS` | `3600` | 过期清理检查间隔（秒） |
| `TASK_POLL_INTERVAL_SECONDS` | `15` | 后台检查会话定时任务 cron 的间隔（秒，5~300） |
| `NOTIFY_RETRY_ATTEMPTS` | `3` | 单个通知渠道失败后的最大尝试次数（1~5）；同一任务的多个渠道会并行发送 |
| `NOTIFY_RETRY_DELAY_MS` | `500` | 通知重试初始退避（毫秒，0~5000，按 1x/2x/4x 递增） |

> 邮箱通知的 SMTP 服务器、端口、账号、授权码、发件人显示名均在每条定时任务里单独配置，不使用容器环境变量。

## 使用流程

### 1. 新建会话

登录后台 →「会话管理」→「新增会话」。例如会话 `bettergi`，静态 Token 留空自动生成：

- 接收 URL：`http://<NAS IP>:8787/hook/bettergi/<token>`
- 列表页静态 Token 默认脱敏，点「复制完整 URL」即可复制真实地址。

### 2. BetterGI 全局通知设置

把 Webhook 地址填为上面的接收 URL（`POST` 即可，body 原样保存）。发送一条测试通知后，在后台「消息」页应能看到记录，中文无乱码。

### 3. 测试收一条消息（curl）

```bash
# 静态 Token：路径方式
curl -X POST "http://<NAS IP>:8787/hook/bettergi/<token>" \
  -H "Content-Type: application/json" \
  -d '{"title":"每日奖励","msg":"已领取","tag":"[daily.reward]"}'

# 请求头方式
curl -X POST "http://<NAS IP>:8787/hook/bettergi" \
  -H "X-Webhook-Token: <token>" -H "Content-Type: application/json" -d '{"a":1}'
```

返回：正确 `200 {"ok":true}`；Token 错误/缺失 `401`；IP 被拒 `403`；会话不存在或已停用 `404`；body 超限 `413`。

### 4. 动态 Token（可选）

默认规则示例（Python）：

```python
import hashlib, hmac
from datetime import datetime
from zoneinfo import ZoneInfo

title = "bettergi"
date_key = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
token = hmac.new(date_key.encode(), title.encode(), hashlib.sha256).hexdigest()[:32]
# 请求：POST http://<NAS IP>:8787/hook/bettergi/<token>
```

后台「会话管理」会显示当前动态 Token 与下次更换倒计时，可直接复制。

### 4.1 可选入站请求签名（HMAC + 防重放）

默认关闭；只有会话编辑页勾选「启用请求签名校验」并填写 16~128 位密钥后才生效。**BetterGI 等只能填写静态 URL、无法设置请求头的发送端保持默认关闭即可**；该功能适合能自定义请求头的脚本/服务端。

请求头：

- `X-Webhook-Timestamp`：秒级 Unix 时间戳（与服务器时间相差不超过配置窗口，默认 300 秒）
- `X-Webhook-Signature`：`sha256=<hex>` 或裸 `<hex>`，其中 `hex = HMAC-SHA256(secret, "{timestamp}.{原始请求体}")`

```python
import hashlib, hmac, time, urllib.request

url = "http://<NAS IP>:8787/hook/bettergi/<token>"
secret = "<会话编辑页填写的签名密钥>"
body = b'{"msg":"signed"}'
ts = str(int(time.time()))
sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
req = urllib.request.Request(url, data=body, headers={
    "Content-Type": "application/json",
    "X-Webhook-Timestamp": ts,
    "X-Webhook-Signature": "sha256=" + sig,
})
urllib.request.urlopen(req)
```

校验顺序：会话/IP/Token → 读取 body → 签名（缺失/过期/错误返回 `401`）→ 同一签名窗口内重复提交返回 `409`（进程内防重放缓存）→ 落库。签名覆盖原始 body 字节，发送时不要重新序列化改变内容。

### 5. 只读查询 API

```bash
curl "http://<NAS IP>:8787/api/messages?source=bettergi&since=2026-12-18T04:00:00&keyword=已领取&token=<READ_API_TOKEN>"
```

返回 `{"ok":true,"count":N,"items":[{id,source,received_at,method,content_type,remote_ip,body,text_content}]}`。`token` 也可放请求头 `X-Read-Token` 或 `Authorization: Bearer <token>`；`limit` 默认 100，最大 500。

**查询 Token 的两种来源**（满足任一即可）：

- **全局 `READ_API_TOKEN`**：可查询所有来源（`source` 可留空）；未配置时全局通道关闭。
- **会话独立查询 Token**：在「会话管理 → 编辑 → 查询 API Token」按会话单独设置，三选一：仅全局 Token / 独立静态 / 独立动态（规则可调：明文、时区、日期格式、算法、长度、容错窗口，页面显示当前 Token 与倒计时）。独立 Token 必须带 `source=<该会话>` 才能查询，且只能查到该会话自己的消息；「仅全局 Token」表示只用部署环境变量 `READ_API_TOKEN` 查询，不会校验接收消息用的 Token。

```bash
# 用会话独立静态查询 Token（放请求头，避免出现在 URL 里）
curl -H "X-Read-Token: <该会话的查询Token>" \
  "http://<NAS IP>:8787/api/messages?source=bettergi&since=2026-12-18T04:00:00&keyword=已领取"

# 青龙里把 WEBHOOK_READ_TOKEN 填为该会话的查询 Token（或全局 READ_API_TOKEN），WEBHOOK_SOURCE 填对应会话即可
```

### 6. Agent 接入（临时 Key + 操作 API）

需要把 Webhook Hub 交给其他 Agent / 插件配置时：

1. 管理员登录后台 →「接入密钥」(`/admin/agent-keys`) → 填写用途、有效期（1～1440 分钟，默认 60）、勾选权限范围 →「生成临时 Key」；**完整 Key 只显示一次**，复制后交给 Agent。
2. 把 [AGENTS.md](./AGENTS.md) 和 [docs/agent-api.md](./docs/agent-api.md) 连同站点地址、临时 Key 一起提供给 Agent。
3. Agent 使用请求头 `Authorization: Bearer whk_...`（或 `X-API-Key: whk_...`）调用 `/api/agent/*`，例如：

```bash
# 自检当前 Key 与权限
curl -H "Authorization: Bearer $WHK" "http://<NAS IP>:8787/api/agent/me"

# 创建会话（响应里的 secret.token / secret.receive_url 只返回一次）
curl -X POST "http://<NAS IP>:8787/api/agent/sessions" \
  -H "Authorization: Bearer $WHK" -H "Content-Type: application/json" \
  -d '{"session":"bettergi","display_name":"BetterGI 通知","display_fields":["event","message"]}'

# 创建任务并测试通知
curl -X POST "http://<NAS IP>:8787/api/agent/tasks" \
  -H "Authorization: Bearer $WHK" -H "Content-Type: application/json" \
  -d '{"session":"bettergi","name":"每日提醒","cron":"0 11 * * *","scope_type":"today","notify_when":"unmatched","conditions":[{"type":"keyword","value":"已领取"}],"notifiers":[{"type":"pushplus","config":{"token":"<PUSHPLUS_TOKEN>"}}]}'
curl -X POST "http://<NAS IP>:8787/api/agent/tasks/1/test-notify" -H "Authorization: Bearer $WHK"
```

- 权限不足返回 `403`（带 `required_scope`）；Key 无效/过期/已吊销返回 `401`；
- 会话创建后 `session` 标识不可修改；新版本启动会自动创建 `agent_api_keys` 表；
- 不再使用或怀疑泄露时，在「接入密钥」页点「吊销」立即失效。

### 7. 会话定时任务与任务独立通知（内置，无需青龙）

进入「定时任务」→「新建任务」，每个任务单独填写以下内容：

| 类型 | 需要填写 | 说明 |
|---|---|---|
| Webhook | 目标 URL、方法、请求头（可选）、请求体模板（可选） | 默认 POST 结构化 JSON；GET 时发 `title` / `content` 查询参数 |
| WebSocket | ws:// 或 wss:// 地址、请求头（可选） | 触发时连接并发送一条 JSON 后断开 |
| 邮箱 | 收件人、SMTP 服务器、SMTP 端口、SMTP 账号、SMTP 授权码/密码、发件人显示名（可选）、主题前缀（可选） | SMTP 配置只保存在当前任务内；465 端口用 SSL，其他端口用 STARTTLS，发件地址使用 SMTP 账号 |
| PushPlus | Token、群组编码（可选）、模板 | 调用 `https://www.pushplus.plus/send` |
| XXTUI（xxtui.com） | API Key、服务地址（默认 `https://www.xxtui.com`）、推送通道（可选） | POST `{api_base}/xxtui/{API_KEY}`，表单参数 `title` / `content` / `from` / `channel`；通道可选 `WX_MP` 微信公众号、`WX_QY_ROBOT` 企业微信、`DING_ROBOT` 钉钉、`FEI_SHU_ROBOT` 飞书、`BARK`、`EMAIL`、`SMS_VOICE`、`CMCC_NEWMSG`、`CUSTOM_HTTP`，留空走默认或后台渠道聚合 |

任务设置：

- 选择所属会话，填写任务名称；
- Cron 可写多行（每行一条标准 5 段表达式，按北京时间），任意一行到点触发；
- 查询范围支持「今日业务日界起（可设 0~23 点，默认 4 点）」「最近 N 小时」「最近 N 分钟（1~10080，适合心跳/静默监控）」「全部历史」；
- 条件支持多行：内容包含 / JSON 字段等于 / JSON 字段包含，可选全部满足或任一满足；通知时机可选符合条件时通知或不符合条件时通知（例如每日检查未领取）；
- 勾选一个或多个通知渠道并填写该任务专属参数；只展示已勾选渠道的配置区，不同任务可配完全不同的渠道和参数（同一任务每种渠道最多一条）。

任务列表支持「立即运行」和「测试通知」验证结果。会话删除时，该会话的定时任务一并删除。

> 注意：内置定时任务要求服务只运行一个容器实例；`webhook_app` 账号需对 `webhook_hub` 库有建表权限（启动时自动创建 `session_tasks` 表）。从旧版（全局通知渠道版）升级时，启动会自动把旧的 `notify_channels` + 任务的 `channel_ids` 映射写入对应任务的 `notifiers`，旧表和旧列保留但不再使用；`/admin/channels` 会重定向到任务列表。

## 青龙每日奖励检查（可选，旧方案）

脚本：`qinglong/check_daily_reward.py`（已同步到 `E:\learn\青龙\daily-reward-check\check_daily_reward_ql.py`）。

- Cron：`0 9 * * *`（每天 9 点，Asia/Shanghai）。
- 业务日界：默认今日 04:00 至脚本运行时刻（可用 `WEBHOOK_DAY_START_HOUR=0` 改为自然日 0 点）；来源 `bettergi`，内容同时包含两个配置的关键字（默认 `daily.reward` 与 `已领取`）。
- 匹配同时识别原始文本和 JSON 中的 `\uXXXX` 转义中文（BetterGI 发送中文可能被转义）。
- 有记录 → 日志「已有记录，无需提醒」，不发邮件；无记录 → 发送未领取提醒；脚本异常 → 发送失败告警邮件并打印堆栈。

示例：提醒内容为「每日委托奖励：已领取」时，设置 `WEBHOOK_KEYWORD_DAILY=每日委托奖励`、`WEBHOOK_KEYWORD_CLAIMED=已领取`。

### 青龙环境变量

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `WEBHOOK_DATA_MODE` | 否 | `api` | `api`（HTTP 只读 API）或 `mysql`（直连 MySQL，需 `pip3 install pymysql`） |
| `WEBHOOK_API_BASE` | api 模式 | `http://host.docker.internal:8787` | Webhook Hub 地址（青龙容器里建议填 `http://192.168.10.77:8787`） |
| `WEBHOOK_READ_TOKEN` | api 模式 | — | 全局 `READ_API_TOKEN` 或对应会话的独立查询 Token |
| `WEBHOOK_MYSQL_HOST/PORT/USER/PASSWORD/DATABASE` | mysql 模式 | 端口 3306 / 库 `webhook_hub` | 只读账号（`webhook_ro`） |
| `WEBHOOK_SOURCE` | 否 | `bettergi` | 来源会话 |
| `WEBHOOK_KEYWORD_DAILY` | 否 | `daily.reward` | 关键字 1（默认同时匹配 `[daily.reward]`）；每日委托奖励场景填 `每日委托奖励` |
| `WEBHOOK_KEYWORD_CLAIMED` | 否 | `已领取` | 关键字 2 |
| `WEBHOOK_DAY_START_HOUR` | 否 | `4` | 业务日界小时，`0` 表示自然日 0 点起算 |
| `XXXTUI_SMTP_SERVER` / `XXXTUI_SMTP_PORT` | 否 | `smtp.163.com` / `465` | SMTP 配置 |
| `XXXTUI_MAIL_USER` / `XXXTUI_MAIL_PASS` | 是（密码） | 运行脚本时由参数/环境变量指定 | 发件邮箱与授权码（**仓库内不保存授权码**） |
| `XXXTUI_MAIL_TO` | 否 | 运行脚本时由参数/环境变量指定 | 收件人，逗号分隔 |
| `XXXTUI_MAIL_FROMNAME` | 否 | `1panel-ali` | 发件人显示名 |

青龙容器里先安装依赖：`pip3 install requests`（api 模式）；mysql 模式另加 `pip3 install pymysql`。  
自测邮件：`python3 check_daily_reward.py --test-email`。

一键配置环境变量和定时任务（本地 Python 直接运行，只依赖标准库）：

```bash
python qinglong/setup_qinglong_daily_reward.py --base-url http://100.100.10.77:5700 --username szjmhxd
```

运行后交互输入青龙密码、bettergi 查询 Token、163 邮箱授权码；脚本会创建/更新全部环境变量，并按 `my/check_daily_reward.py` 创建或更新每天 11:00 的定时任务「每日委托奖励检查」。

## 本地开发与测试

```bash
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
.venv\Scripts\python.exe -m pytest -q        # 110 passed
```

本地不带 `.env` 也可直接运行 `python -m app` 查看 `/healthz` 与登录页（数据库不可用时接口会明确报错，恢复后自动重连）。

## 设计说明

管理后台页面遵循 [apple-design-skill](https://github.com/dickwu/apple-design-skill) 的网页构建轨道（`references/web-build.md`）：使用其语义色/类型阶梯 tokens，桌面宽屏为左侧边栏 + 顶部工具栏、窄屏为底部标签栏；控件遵循 `buttons.md › Best practices`（44px 命中区、主按钮 1~2 个）、`toggles.md`（开关用于单一开关设置）、`lists-and-tables.md`（消息以列表行呈现，详情页看完整内容）、`writing.md`（按钮用动词、错误信息给出修复方式）。已用该 skill 的 `scripts/contrast.mjs` 校验 `app/static/app.css`，浅色/深色全部文本对比度 ≥ 4.5:1。

## 备份

数据全部在 MySQL。仓库提供备份脚本 `scripts/backup_mysql.sh`（默认使用容器 `mysql8`、数据库 `webhook_hub`，输出 gzip 压缩的完整 dump 到 `/vol1/1000/backup/webhook-hub`，并自动清理超过保留天数的旧备份）：

```bash
# 在 NAS 部署目录执行（MySQL 容器内已有 MYSQL_ROOT_PASSWORD 时可不传密码；也可显式传 MYSQL_PASSWORD）
MYSQL_CONTAINER=mysql8 MYSQL_DATABASE=webhook_hub ./scripts/backup_mysql.sh

# 可选：加入 crontab（每天 03:10 备份，保留 14 天）
crontab -e
10 3 * * * MYSQL_CONTAINER=mysql8 MYSQL_DATABASE=webhook_hub MYSQL_PASSWORD='***' /vol1/1000/docker/webhook/scripts/backup_mysql.sh >> /vol1/1000/backup/webhook-hub/backup.log 2>&1
```

脚本会检查 dump 中出现 `Dump completed` 且 `gzip -t` 校验通过后才替换为正式文件；失败时保留退出码非 0，便于 cron 告警。恢复示例：`gunzip -c webhook_hub_YYYYMMDD_HHMMSS.sql.gz | docker exec -i mysql8 mysql -uroot -p webhook_hub`。

> 升级说明：新版本启动时会自动为 `titles` 补 `signature_secret` / `signature_window_seconds` 列、为 `messages` 补 `search_text` 列并回填历史消息，并创建 `agent_api_keys` 表（Agent 临时 Key，仅存 SHA-256 哈希）；首次启动回填耗时取决于消息数量，之后启动会快速跳过。登录失败限流缓存与 HMAC 防重放缓存为进程内存储，服务重启后自动清空。