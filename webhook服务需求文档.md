# 自建 Webhook 接收服务 需求文档

- 版本：v1.7
- 日期：2026-12-21
- 关联项目：青龙（`E:\learn\青龙`）
- 状态：已实现并在 NAS 上线运行（持续迭代）

---

## 1. 背景

当前每日奖励检查链路：

```
Windows（BetterGI 通知） → xxtui 推送平台（云端） → 青龙脚本抓取 xxtui 历史页 → SQLite → 判断 → 邮件提醒
```

问题：

- xxtui 已把历史查询接口从 `/xxtui/history/{key}`（公开）改为 `/xxtui/history`（登录态，返回 `code:1007 no login`），旧链路失效。
- 若继续用 xxtui 需定期手动更新登录 Cookie，且 Cookie 会过期，维护成本高。
- 历史数据落在第三方平台，不可控。

因此决定：**脱离 xxtui，在 NAS 上自建 Webhook 接收服务**，作为后续所有 webhook 通知的统一接收、落库、查看入口。

---

## 2. 目标

1. 提供一个自托管（Docker）的 Webhook 接收服务，接收来自不同来源的 HTTP 通知并原样存入 MySQL。
2. 提供 Web 管理页面，可分页查看/检索收到的消息。
3. 默认只接受携带有效 Token 的请求，无 Token 或 Token 错误的请求拒绝；Token 校验方式、动态规则、IP 黑白名单均按会话独立可配。
4. 支撑「每日奖励检查」业务：BetterGI 发来的「已领取」通知能被可靠落库，由青龙在每天 4 点业务日界后检查并邮件提醒。
5. 架构可扩展：后续新增其它 webhook 来源时，只需新增一个来源/Token，不改服务代码。

## 3. 非目标（本期不做）

- 不做推送转发（微信/企业微信/钉钉/飞书等渠道分发）。
- 不做公网多租户、高可用集群、消息队列。
- 不做复杂工作流编排（n8n 类能力）。
- 不迁移 xxtui 的历史消息（原 SQLite 中数据为空）。

---

## 4. 用户与运行环境

| 项 | 说明 |
|---|---|
| 发送端 | Windows 机器上的 BetterGI「全局通知设置」；后续还会有其它脚本/服务/监控的 webhook |
| 接收端 | NAS（飞牛 fnOS）上的 Docker 容器，与 MySQL 容器同机/同 Docker 网络 |
| 消费端 | 青龙面板（Docker）上的定时任务脚本，需读取 MySQL（或通过服务 API 查询） |
| 数据库 | NAS 上已有的 MySQL Docker 实例，新建独立库/表，不与其它业务混表 |
| 访问方式 | 局域网为主（Windows → NAS 内网 IP:端口）；是否经反向代理暴露公网待确认 |

---

## 5. 功能性需求

### FR-1 Webhook 接收

- 接收 `POST` 请求，支持任意来源的 JSON / 表单 / 纯文本 body，**不校验业务字段结构**，原样保存。
- URL 形如 `POST /hook/<会话>` 或 `POST /hook/<会话>/<token>`，**URL 必须包含会话**（会话即来源标识，按路径区分来源）；会话及该会话下的各项设置见 FR-2。
- 处理逻辑：会话匹配 → IP 策略 → 校验 Token → 写 MySQL → 返回 `200 {"ok":true}`；响应要快（建议 < 500ms），避免发送端超时。
- 记录字段至少包含：来源(source)、接收时间(Asia/Shanghai)、HTTP 方法、Content-Type、远端 IP、原始 body、可选的提取文本（用于关键字搜索）。
- 写库失败返回 5xx 并记录日志，不静默丢数据。

### FR-2 会话（Title）与鉴权

**核心概念：会话（Title）** = 一个 webhook 接收条目的唯一标识，出现在 URL 路径中（`/hook/<会话>/...`）。**每个会话的以下全部设置相互独立**，在 Web 页面配置，保存即生效，新增/修改/停用无需改代码、无需重启服务。

| 设置项 | 取值 | 说明 |
|---|---|---|
| 会话（title） | URL 安全短名（字母/数字/`-`/`_`，≤64 字符），唯一 | URL 必须包含会话，例如 `http://<NAS IP>:<端口>/hook/bettergi/<token>` |
| 显示名 / 备注 | 任意文本 | 仅页面展示用，如「BetterGI 每日奖励」 |
| 启用开关 | 启用 / 停用 | 停用后该会话的请求一律拒绝，不写库 |
| Token 传递方式 | 路径 / 请求头 `X-Webhook-Token` / 两者均可 | 可分别开关。适配只能配 URL 的发送端（BetterGI：Token 放路径）和能配 Header 的发送端 |
| Token 校验模式 | 关闭 / 静态 / 动态 | 关闭：不要求传 Token（**已确认允许**，默认仍为静态）；静态：固定 Token；动态：按规则实时计算 |
| 静态 Token | ≥32 位随机串 | 可一键生成/轮换；页面脱敏显示，日志不打印 |
| 动态 Token 规则 | 见下 | 每个会话独立一份规则 |
| IP 黑白名单 | 不限制 / 白名单 / 黑名单 + 名单内容 | 名单支持单 IP 与 CIDR 网段，逗号或换行分隔；每个会话独立 |

**动态 Token 规则（每个会话可单独配置）**

- 默认规则：**明文 = 会话（title），密钥 = UTC+8（Asia/Shanghai）日期**，用密钥加密明文得到密文作为 Token。
- 默认算法（已选型）：**HMAC-SHA256**，`token = hex( HMAC-SHA256( key = "YYYYMMDD"(Asia/Shanghai), msg = 会话 ) )`，小写十六进制，默认取前 32 位（16 字节），可配为完整 64 位。
- 示例：会话 `bettergi`，日期 `2026-12-18` → 密钥 `20261218` → 明文 `bettergi` → 密文即当日 Token。
- 时间粒度默认按「天」，每天 00:00（Asia/Shanghai，与业务日界 04:00 同为 UTC+8）自动更换；无需在服务端存储密钥，Token 由会话与日期实时算出。
- 可配参数（每个会话独立，默认值如上）：
  - `clear_text`：明文来源，默认会话（可改为自定义字符串）
  - `date_tz`：日期时区，默认 `Asia/Shanghai`（UTC+8）
  - `date_format`：密钥日期格式，默认 `YYYYMMDD`（可选 `YYYY-MM-DD`、`YYYYMMDDHH` 等，按需支持到小时/分钟）
  - `algorithm`：`HMAC-SHA256`（默认）/ `HMAC-SHA1`
  - `token_length`：输出长度，默认 32 位（可选 64 位完整）
- 校验：收到 Token 后按当前时间（及容错窗口内的相邻周期，默认 ±1 天，可关闭）计算比对，任一命中即通过；缺失/不匹配返回 401，不写库。
- 页面提供「当前动态 Token + 下次变更倒计时」展示与一键复制，便于给发送端配置和自测；不发日志、不回显在访问日志中。

**IP 黑白名单判定（每个会话独立，在 Token 校验之前执行）**

- 黑名单命中 → 拒绝 403；启用白名单且来源 IP 不在名单内 → 拒绝 403；均不写库。
- 默认取 TCP 直连远端 IP；**默认信任反向代理头**（`X-Forwarded-For` / `X-Real-IP`），因为通常经过局域网代理，且电脑和 NAS 上可能开着其他代理未关闭。
- 客户端 IP 解析顺序：`X-Forwarded-For` 第一个 IP → `X-Real-IP` → TCP 直连远端 IP；白名单/黑名单基于解析后的客户端 IP 判定。
- 是否信任代理头做成全局开关，默认开启（可关闭）。

**校验顺序**：会话存在且启用 → IP 策略 → Token 校验（模式为「关闭」则跳过）→ 写库 → 返回 200。错误 Token 返回 401，IP 拒绝 403，会话不存在或已停用返回 404，均不写库。

### FR-3 存储（MySQL）

- 数据落 NAS 现有 MySQL，独立库（如 `webhook_hub`）+ 表 `messages`（消息）与 `titles`（会话配置）。
- 建议表结构：

```sql
CREATE TABLE messages (
  id          BIGINT AUTO_INCREMENT PRIMARY KEY,
  source      VARCHAR(64)  NOT NULL COMMENT '来源，如 bettergi / uptime / gitlab',
  received_at DATETIME     NOT NULL COMMENT '接收时间，Asia/Shanghai',
  method      VARCHAR(10)  NOT NULL,
  content_type VARCHAR(255),
  remote_ip   VARCHAR(64),
  body        LONGTEXT     NOT NULL COMMENT '原始 body',
  text_content MEDIUMTEXT  COMMENT '提取出的可读文本，供关键词检索',
  KEY idx_received_at (received_at),
  KEY idx_source_time (source, received_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

- 会话配置表（FR-2 每个会话的独立设置，一行一个会话；`messages.source` 对应 `titles.title`）：

```sql
CREATE TABLE titles (
  id              BIGINT AUTO_INCREMENT PRIMARY KEY,
  title           VARCHAR(64)  NOT NULL UNIQUE COMMENT 'URL 路径中的会话标识',
  display_name    VARCHAR(128) COMMENT '显示名/备注',
  enabled         TINYINT(1)   NOT NULL DEFAULT 1,
  token_mode      ENUM('off','static','dynamic') NOT NULL DEFAULT 'static' COMMENT 'Token 校验模式',
  token           VARCHAR(128) NULL COMMENT '静态 Token',
  token_in_path   TINYINT(1)   NOT NULL DEFAULT 1 COMMENT '允许路径传 Token',
  token_in_header TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '允许 X-Webhook-Token 头传 Token',
  ip_policy       ENUM('none','whitelist','blacklist') NOT NULL DEFAULT 'none',
  ip_list         TEXT NULL COMMENT 'IP/CIDR 列表',
  dynamic_rule    JSON NULL COMMENT '动态 Token 规则：clear_text/date_tz/date_format/algorithm/token_length/window',
  created_at      DATETIME NOT NULL,
  updated_at      DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

- 字符集 `utf8mb4`；时间统一按 Asia/Shanghai 存储。
- 写入使用连接池；MySQL 账号使用最小权限：本服务对该库需 `messages` 的 INSERT/SELECT/DELETE（清理）和 `titles` 的 INSERT/UPDATE/SELECT/DELETE；青龙查询账号只读 `messages`。

### FR-4 Web 管理页面

- 提供浏览器页面（服务自带，无需另装 phpMyAdmin 也可用）：
  - 消息列表：分页、按时间倒序；显示来源、时间、内容摘要。
  - 筛选：按来源、时间范围（快捷「今天 4 点后」等）、关键字搜索。
  - 详情：查看完整 body / 原始 JSON。
  - 可选：删除单条/批量清理。
- Web 页面本身需要登录保护（账号密码或管理员 Token），防止局域网内无权限查看。
- 会话管理（每个会话独立配置）：新增/编辑/停用/删除会话；设置 Token 传递方式（路径 / 请求头）、Token 校验模式（关闭/静态/动态）、静态 Token（生成/轮换）、动态 Token 规则（明文来源、日期时区/格式、算法、输出长度、容错窗口）、IP 黑白名单；保存即生效。
- 页面展示每个会话的完整接收 URL（便于复制给发送端）、当前动态 Token 及下次变更倒计时；静态 Token 默认脱敏显示。
- 响应式不强求，桌面浏览器可用即可。

### FR-5 数据保留与清理

- 支持配置保留天数（默认建议 30 天），定时或查询时清理过期数据。
- 保留规则按会话独立设置（每个「会话/来源」单独配置）：跟随全局 / 自定义 N 天 / 永久保留；未单独设置的会话与已删除会话的残留消息按全局天数清理，定时清理与手动清理使用同一套规则。
- 每日奖励判断所需的当天数据必须可靠保留（至少覆盖 4 点日界前一天的余量）。

### FR-6 查询接口（供青龙脚本）

两种方式二选一或同时提供，实施时确认：

- **A. 青龙直接查 MySQL**：青龙脚本用只读账号执行 SQL：查 `received_at >= 今天 04:00` 且 `text_content LIKE '%…%'` 的记录。
- **B. HTTP 只读 API**：`GET /api/messages?source=&since=&keyword=&token=<read_token>`，青龙用 `requests` 调用。
- **查询鉴权（v1.6）**：全局 `READ_API_TOKEN` 可查所有来源；每个会话可独立设置查询 Token：跟随全局 / 静态 / 动态（默认规则同动态接收 Token），独立 Token 仅限查询 `source=<该会话>` 的消息。Token 可通过 `?token=`、`X-Read-Token` 或 `Authorization: Bearer` 传递。

### FR-7 每日奖励检查（青龙侧）

保留现有业务规则和邮件推送，仅替换数据来源：

- 业务日界：每天 **04:00（Asia/Shanghai）**；检查范围 = 今日 04:00 至脚本运行时刻。
- 命中条件：来源为 BetterGI，内容同时包含 `daily.reward`（或 `[daily.reward]`）与 `已领取`（关键字做成可配置，上线前用 BetterGI 真实推送样本校准）。
- 有记录 → 日志「已有记录，无需提醒」，不发邮件。
- 无记录 → 发送「每日奖励未领取提醒」邮件（沿用现有 SMTP、发件人、收件人，支持环境变量覆盖）。
- 脚本异常（连不上库、代码异常等）→ 发送「失败告警」邮件并输出堆栈。
- 定时：青龙 Cron `0 9 * * *`（每天 9 点），时区固定 Asia/Shanghai。
- 日志只输出到 stdout，青龙日志面板可见。
- 移除：xxtui 历史抓取、Cookie、SQLite（`genshin_bettergi_xxtui.db`）、4 点翻页同步逻辑。

---

## 6. 非功能性需求

| 类别 | 要求 |
|---|---|
| 部署 | Docker 单容器优先，提供 `docker-compose.yml`；接入现有 MySQL（同一 Docker 网络或 host 内网地址）；一条命令启动 |
| 资源 | 常驻内存尽量 < 200MB（自建轻量方案）；CPU 占用可忽略 |
| 安全 | 默认写入必须 Token 校验（每个会话可设为静态/动态/关闭）；支持按会话配置 IP 黑白名单；Web/API 需鉴权；Token 不回显在日志和页面明文里（静态 Token 脱敏）；默认仅局域网访问，不直接暴露公网 |
| 可靠性 | 容器 `restart: unless-stopped`；异常日志清晰；数据库断开后能自动重连 |
| 可维护性 | 配置走环境变量（端口、MySQL 连接、Token、保留天数、Web 登录口令）；数据在 MySQL 可随时备份 |
| 兼容性 | 能接任意 JSON 结构的 webhook；对 body 大小做合理上限（如 1~5MB，可配置） |
| 时区 | 容器 `TZ=Asia/Shanghai`，业务日界 04:00 不漂移 |

---

## 7. 方案选型（待确认）

| 方案 | 优点 | 缺点 | 结论 |
|---|---|---|---|
| **自建极简接收服务**（FastAPI/Flask + pymysql + 简易网页） | 完全贴合需求；轻量；Token/页面/表结构自定义；代码量小易维护 | 需要写并维护约 100~200 行代码 + 前端页面 | **推荐** |
| n8n | 现成、生态成熟、可编排 | 偏重；不是消息收件箱；MySQL 非一等支持；升级破坏性变更；许可 fair-code | 备选，仅在后续需要大量自动化编排时考虑 |
| 开源 request-bin（Hooklex / Testhooks / hookdash / webhook.site 自托管等） | 现成、有 Web 页面 | 存储为 SQLite/PostgreSQL，不满足 MySQL；偏调试工具 | 不采用 |
| Gotify | 有 MySQL、有页面、原生应用 Token | 只接受固定 message 格式，接不了第三方任意 webhook | 不采用 |

---

## 8. 现有资产

| 文件 / 配置 | 说明 | 处理 |
|---|---|---|
| `E:\test\python\xxtui\xxtui_query\check_daily_reward.py` | Windows 原版脚本 | 保留作参考，不再用于 xxtui |
| `E:\test\python\xxtui\xxtui_query\check_daily_reward_fnos.py` | fnOS 版脚本 | 同上 |
| `E:\learn\青龙\check_daily_reward_ql.py` | 青龙版（含 Cookie 方案） | 改造为查新数据源，去掉 xxtui/SQLite |
| `E:\learn\青龙\genshin_bettergi_xxtui.db` | SQLite（无数据） | 废弃可删 |
| BetterGI 全局通知设置 | 当前指向 xxtui（或旧 webhook 地址） | 改填新服务 URL：`http://<NAS内网IP>:<端口>/hook/<token>` |
| 163 SMTP 邮箱配置 | 发件 `***@163.com` → `***@qq.com` | 保留，环境变量可覆盖 |

---

## 9. 验收标准

- [ ] `docker compose up -d` 后服务正常运行，容器重启后数据不丢。
- [ ] 使用正确 Token 的 POST 请求被写入 MySQL，返回 200；无 Token / 错误 Token 返回 401/403 且不写库。
- [ ] 每个会话的 Token 传递方式、校验模式（关闭/静态/动态）、动态规则、IP 黑白名单独立生效，修改一个会话不影响其它会话。
- [ ] URL 必须包含会话（`/hook/<会话>/...`），不存在的会话或已停用会话返回 404 且不写库。
- [ ] 动态 Token：按「会话明文 + UTC+8 日期密钥 + HMAC-SHA256」规则计算且在当前日期（含容错窗口）内的 Token 通过，错误或缺失返回 401 且不写库；页面显示当前动态 Token 和下次变更倒计时。
- [ ] IP 黑白名单：黑名单命中或白名单外来源返回 403 且不写库。
- [ ] 浏览器打开 Web 页面需登录，能分页查看消息、按来源/时间/关键字筛选、查看完整内容。
- [ ] BetterGI 测试通知能被接收并出现在页面和 MySQL 中，中文无乱码。
- [ ] 青龙脚本在「今日 4 点后无已领取记录」时发出未领取提醒邮件；有记录时不发。
- [ ] 数据库连接失败等异常时，青龙脚本发出失败告警邮件并打印堆栈。
- [ ] 4 点日界在容器时区为 UTC 时仍正确（以 Asia/Shanghai 计算）。
- [ ] 新增一个来源只需加 Token，无需改代码即可接入。

---

## 10. 待确认问题

1. 部署形态：确认走「自建极简服务」，还是仍想用 n8n？
2. 服务监听端口（如 8787）及是否需要经反向代理/HTTPS 暴露到公网？
3. Web 管理页面登录方式：账号密码 / 单管理员 Token / 复用服务 Token？
4. 数据保留天数（默认 30 天？）。
5. 青龙侧取数方式：直连 MySQL（只读账号）还是走 HTTP 查询 API？
6. BetterGI 实际推送的请求体样本（字段、编码格式），用于确认关键字匹配规则（`daily.reward` / `已领取`）。
7. 后续计划接入的其它 webhook 来源清单（用于预留 source 命名和 Token）。
8. NAS 上 MySQL 的连接信息（库名、账号、端口、Docker 网络名）。

**已确认（原待确认问题 9~11）**

- Token 校验模式「关闭」：**允许**，每个会话可自行开启；默认仍为静态。
- 动态 Token 默认规则：**明文 = 会话，密钥 = UTC+8 日期，算法 HMAC-SHA256**（小写十六进制，默认取前 32 位）；可按会话配置明文、日期时区/格式、算法、输出长度、容错窗口。
- IP 黑白名单支持 CIDR 网段；**默认信任反向代理头**（`X-Forwarded-For` / `X-Real-IP`），解析顺序 XFF 第一个 IP → X-Real-IP → TCP 直连 IP；信任开关默认开启，可关闭。

---

## 11. 实施记录（v1.3）

- 方案：自建极简服务 **FastAPI + pymysql(DBUtils 连接池) + Jinja2 页面**，单 Docker 容器，默认端口 8787；代码仓库 <https://github.com/szjmhxd/webhook-hub>。
- Web 登录：账号密码（`ADMIN_USERNAME` / `ADMIN_PASSWORD`），签名 Cookie 会话 + CSRF 校验。
- 取数方式：HTTP 只读 API 与只读 MySQL 直连 **均提供**；青龙脚本默认走 API（`WEBHOOK_DATA_MODE=api`），可切换 `mysql`。
- 数据保留：默认 30 天，后台每小时清理一次，管理页可手动清理。
- 青龙脚本：`qinglong/check_daily_reward.py`（本地副本 `E:\learn\青龙\daily-reward-check\check_daily_reward_ql.py`）。
- 管理后台页面使用 apple-design-skill 构建，对比度已通过 `scripts/contrast.mjs` 校验。
- 自动更新（v1.4）：参考 <https://szjmhxd.github.io/posts/b7f3c9d2/> —— GitHub Actions（`.github/workflows/build-and-push.yml`）在 push main / tag v* 时用 buildx 构建镜像并推送 GHCR（`ghcr.io/szjmhxd/webhook-hub`，标签 `latest` / `main` / 裸短 commit，2026-12-18 首次构建成功，当前包因仓库公开而匿名可拉取），构建参数 `BUILD_VERSION=<短commit>` 注入镜像，`/api/health`（与 `/healthz` 同）返回 `{"ok":true,"version":"<短commit>","db":true}`，管理页与登录页页脚同步显示版本；NAS 上 `docker-compose.yml` 运行 `ghcr.io/szjmhxd/webhook-hub:latest` + `containrrr/watchtower`（`WATCHTOWER_LABEL_ENABLE=true` + 容器 label `com.centurylinklabs.watchtower.enable=true`，`WATCHTOWER_POLL_INTERVAL=300`、`WATCHTOWER_CLEANUP=true`、`DOCKER_API_VERSION=1.44`；compose 中保留了私有包凭据挂载的注释备用），并带 `/api/health` healthcheck 与 json-file 日志轮转。仓库 Workflow 默认权限已设为 Read and write。日常更新流程：`git push` → Actions 约 1 分钟构建 → 最多 5 分钟 watchtower 自动拉新重启，`curl /api/health` 看 version 变化验证；手动触发 `docker exec webhook-hub-watchtower /watchtower --run-once`。
- 消息列表刷新（v1.5）：消息页支持手动刷新（保留筛选条件）与自动定时刷新，频率 5 秒 / 10 秒 / 30 秒 / 1 分钟 / 5 分钟可调，偏好保存在浏览器 localStorage；编辑筛选或标签页不可见时自动暂停。
- 会话级消息保留（v1.5）：`titles.retention_days`（NULL=跟随全局，0=永久保留，>0=单独天数；旧库启动时自动 ALTER TABLE 补列），会话编辑页新增「消息保留」分段选择，会话列表展示保留徽章；定时清理与手动「清理过期消息」均按该规则执行，会话删除后其残留消息回退按全局天数清理。
- 会话级查询 Token（v1.6）：`titles` 新增 `read_token_mode`（global/static/dynamic，旧库启动自动补列）、`read_token`、`read_dynamic_rule`；会话编辑页新增「查询 API Token」一节（静态可生成/轮换/显示当前值，动态可配规则并显示当前 Token 与倒计时）；`GET /api/messages` 校验顺序：全局 READ_API_TOKEN（任意来源）→ 指定 source 对应会话的独立静态/动态查询 Token；仅配置会话 Token 时无 source 请求返回 503，错误 Token 返回 401。
- 会话命名与查询 Token 说明（v1.7）：界面与文档将「标题」统一改称「会话」（路由 `/admin/titles` 与数据库表 `titles` 保持兼容不变）；查询 API Token 的「跟随全局」更名为「仅全局 Token」，并明确它只使用部署环境变量 `READ_API_TOKEN`、不会校验接收消息用的 Token，未配置全局 Token 时该模式无法查询。
- 内嵌图片展示（v1.7）：消息 JSON 中 `data:image/...;base64` 或裸 base64 的 JPEG/PNG/GIF/WEBP（如 BetterGI 的 `screenshot` 字段）会自动在消息列表显示缩略图、详情页显示原图（`GET /admin/messages/{id}/images/{index}`，仅登录后可访问）；原始内容区省略 base64，图片接口带 `X-Content-Type-Options: nosniff`。
- 会话级关键字段（v1.7）：`titles.display_fields` JSON 数组（旧库启动自动补列），会话编辑页「消息展示」可配置最多 12 个字段路径（逗号分隔，支持 `data.title`、`items.0.name` 等点路径，并提示最近一条消息包含的字段）；消息列表与详情页突出展示这些字段的值，底层通过 MySQL `JSON_EXTRACT` 仅取所需字段，不把完整 body 拉回应用层。测试增至 65 项。
- SQL 百分号转义修复（v1.7）：消息列表用于标记内嵌图片的 `LIKE '%/9j/%'` 等字面量 `%` 在 pymysql 带参数执行时会触发 `unsupported format character '/'`，已全部转义为 `%%`，并新增模拟 pymysql `%` 格式化的回归测试。
- 待 NAS 部署后确认：反向代理/HTTPS、MySQL 实际连接信息、BetterGI 真实推送样本关键字校准、NAS 上 watchtower 自动拉取重启实测。
- 内置会话定时任务与任务独立通知（v1.8）：
  - `session_tasks` 表保存所属会话 title、名称、启用、cron_expr 多行、查询范围 today/recent/all、业务日起点小时、回溯小时数、条件逻辑 all/any、conditions JSON、notify_when matched/unmatched、notifiers JSON（每任务独立保存通知渠道 `[{type, config}]`，同一任务每种类型最多一条）以及最近运行状态。不设全局共享通知渠道表。
  - 新增 `app/task_engine.py`：后台调度循环（`TASK_POLL_INTERVAL_SECONDS` 默认 15 秒）按 Asia/Shanghai 的 croniter 匹配，同一任务同一分钟不重复触发；查询消息后本地判断关键字（兼容 `\uXXXX` 转义）与 JSON 字段条件；逐个发送该任务自身配置的渠道，支持部分失败记录；Webhook 支持 POST JSON/自定义模板/GET，WebSocket 发送 JSON，邮箱在任务内独立配置 SMTP 服务器/端口/账号/授权码/发件人显示名（不依赖容器环境变量），PushPlus 调 `/send`，XXTUI 调 xxtui.com 的 POST `{api_base}/xxtui/{API_KEY}`（默认 `https://www.xxtui.com`，表单参数 `title`/`content`/`from`/`channel`，支持 `WX_MP`、`WX_QY_ROBOT`、`DING_ROBOT`、`FEI_SHU_ROBOT`、`BARK`、`EMAIL`、`SMS_VOICE`、`CMCC_NEWMSG`、`CUSTOM_HTTP`）。
  - 新增 `/admin/tasks`（列表/新建/编辑/启停/删除/立即运行/测试通知，按会话筛选），通知渠道在任务表单内联勾选并填写该任务专属参数（Webhook / WebSocket / 邮箱 / PushPlus / XXTUI），仅展示已勾选渠道的配置区（服务端渲染初始隐藏 + 前端切换）；Token/授权码脱敏显示、编辑留空保留原值；静态资源 URL 附带版本参数避免旧缓存；表单提示与文档不再展示个人邮箱默认值；侧边栏与底部标签栏新增「定时任务」；会话列表增加该会话的任务数量入口；会话删除时关联任务一并删除。旧 `/admin/channels` 地址重定向到任务列表。
  - 兼容旧版全局渠道数据：启动时若存在旧 `notify_channels` 表，会把旧任务 `channel_ids` 引用的渠道配置迁移到 `session_tasks.notifiers`（已有 notifiers 的任务跳过）；旧表与旧列暂不删除、不再读取。
  - 依赖新增 `croniter==6.0.0`、`websockets==13.1`；测试增至 82 项；页面复用既有 Apple 风格 tokens 并已通过 `scripts/contrast.mjs` 校验。
- 会话图片字段配置（v1.9）：`titles.image_fields` JSON 数组（旧库启动自动补列），会话编辑页「消息展示」新增「图片字段」，最多 12 个字段路径（逗号分隔，支持点路径与数组下标，如 `screenshot`、`extra.pic`、`list_pics`），可同时配置多个字段，按字段顺序提取其中所有图片（支持单张图片字符串、图片数组、嵌套对象）并在消息列表显示多张缩略图、详情页一起显示原图；自动识别带 `data:image/...;base64` 前缀或裸 base64 的字段值，并通过文件头校验只放行 JPEG/PNG/GIF/WEBP；图片接口 `GET /admin/messages/{id}/images/{index}` 与详情页按所属会话的图片字段提取，图片字段留空时保持自动扫描整条消息的旧行为。消息列表仍通过 MySQL `JSON_EXTRACT` 只取字段类型/长度/前 96 字判断是否有图，不拉回完整 body；会话列表显示「图片字段」徽章。测试增至 87 项。
- 定时任务运行日志查询（v1.9）：新增 `task_run_logs` 表（启动自动建表，记录 task_id、会话、任务名快照、运行时间、触发方式 schedule/manual、状态、结果说明）；`Store.record_task_run` 在更新 `session_tasks.last_*` 的同时追加一条日志，每个任务保留最近 300 条；`run_task(..., manual=True)` 区分手动运行与定时触发，所有执行分支（跳过/已通知/部分通知/失败/异常/调度异常）都会写入日志。任务卡片新增「运行日志」入口，页面 `/admin/tasks/{task_id}/logs` 支持按状态筛选（全部/已通知/无需通知/部分通知/通知失败）与分页，展示触发方式、状态、时间和结果说明；删除任务或会话时同步清理对应日志。测试增至 88 项。