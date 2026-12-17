# Webhook Hub

自建 Webhook 接收服务：接收任意来源的 HTTP 通知，Token / IP 黑白名单 / 动态 Token 按标题独立校验，原样落库 MySQL，并提供 Web 管理页面与只读查询 API。

需求文档：[webhook服务需求文档.md](./webhook服务需求文档.md)

## 快速开始（NAS / Docker）

```bash
cp .env.example .env
# 编辑 .env：MySQL 连接、管理员账号密码、SESSION_SECRET、READ_API_TOKEN
docker compose up -d --build
```

首次启动会自动创建 `messages`、`titles` 两张表（需要库已存在，或给账号 CREATE 权限）。也可手动执行 `sql/schema.sql`。

详细部署、配置、青龙接入说明见下文（持续补充）。