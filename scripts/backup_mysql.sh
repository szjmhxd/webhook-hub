#!/usr/bin/env bash
# Webhook Hub MySQL 定时备份脚本（在飞牛 NAS 或任意有 docker 的 Linux 主机运行）
#
# 用法：
#   MYSQL_PASSWORD='你的MySQL密码' ./scripts/backup_mysql.sh
# 可配置环境变量：
#   MYSQL_CONTAINER    MySQL 容器名，默认 mysql8
#   MYSQL_USER         备份账号，默认 root（若容器内已设置 MYSQL_ROOT_PASSWORD 可留空密码）
#   MYSQL_PASSWORD     备份账号密码；留空时尝试复用容器内 MYSQL_ROOT_PASSWORD
#   MYSQL_DATABASE     数据库名，默认 webhook_hub
#   BACKUP_DIR         备份目录，默认 /vol1/1000/backup/webhook-hub
#   KEEP_DAYS          保留天数，默认 14 天
#
# 建议 crontab（每天 03:10）：
#   10 3 * * * MYSQL_PASSWORD='***' /vol1/1000/docker/webhook/scripts/backup_mysql.sh >> /vol1/1000/backup/webhook-hub/backup.log 2>&1

set -euo pipefail

MYSQL_CONTAINER="${MYSQL_CONTAINER:-mysql8}"
MYSQL_USER="${MYSQL_USER:-root}"
MYSQL_PASSWORD="${MYSQL_PASSWORD:-}"
MYSQL_DATABASE="${MYSQL_DATABASE:-webhook_hub}"
BACKUP_DIR="${BACKUP_DIR:-/vol1/1000/backup/webhook-hub}"
KEEP_DAYS="${KEEP_DAYS:-14}"

command -v docker >/dev/null 2>&1 || { echo "[backup] 未找到 docker 命令" >&2; exit 1; }
mkdir -p "$BACKUP_DIR"

STAMP="$(date +%Y%m%d_%H%M%S)"
TMP_FILE="$BACKUP_DIR/.${MYSQL_DATABASE}_${STAMP}.sql.tmp"
GZ_TMP="$BACKUP_DIR/.${MYSQL_DATABASE}_${STAMP}.sql.gz.tmp"
FINAL_FILE="$BACKUP_DIR/${MYSQL_DATABASE}_${STAMP}.sql.gz"

cleanup() {
  rm -f "$TMP_FILE" "$GZ_TMP"
}
trap cleanup EXIT

echo "[backup] 开始备份 ${MYSQL_DATABASE}（容器 ${MYSQL_CONTAINER}，${STAMP}）"

# 优先使用显式密码；未设置时复用容器内 MYSQL_ROOT_PASSWORD（适用于官方 mysql 镜像）
if [ -n "$MYSQL_PASSWORD" ]; then
  docker exec -e MYSQL_PWD="$MYSQL_PASSWORD" "$MYSQL_CONTAINER" \
    mysqldump -u"$MYSQL_USER" --single-transaction --quick --routines --triggers --hex-blob \
    "$MYSQL_DATABASE" > "$TMP_FILE"
else
  docker exec "$MYSQL_CONTAINER" sh -c '
    if [ -n "${MYSQL_PWD:-}" ]; then
      export MYSQL_PWD
    elif [ -n "${MYSQL_ROOT_PASSWORD:-}" ]; then
      export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
    fi
    exec mysqldump -u"$1" --single-transaction --quick --routines --triggers --hex-blob "$2"
  ' sh "$MYSQL_USER" "$MYSQL_DATABASE" > "$TMP_FILE"
fi

if [ ! -s "$TMP_FILE" ] || ! grep -q "Dump completed" "$TMP_FILE"; then
  echo "[backup] 备份失败：dump 文件为空或未出现 Dump completed" >&2
  exit 1
fi

gzip -9 -c "$TMP_FILE" > "$GZ_TMP"
gzip -t "$GZ_TMP"
mv -f "$GZ_TMP" "$FINAL_FILE"

# 清理超过保留天数的旧备份（只匹配本脚本生成的文件名）
find "$BACKUP_DIR" -maxdepth 1 -type f -name "${MYSQL_DATABASE}_*.sql.gz" -mtime +"$KEEP_DAYS" -delete

SIZE="$(du -h "$FINAL_FILE" | awk '{print $1}')"
echo "[backup] 备份成功：${FINAL_FILE}（${SIZE}）"