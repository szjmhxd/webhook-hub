#!/usr/bin/env bash
# 判断 watchtower 为什么没有更新 webhook-hub：
#   A. 连不上 GitHub / GHCR（网络、DNS、代理、超时）
#   B. 能连上，但 GitHub 上 latest 没有新镜像（Actions 未完成、构建失败或未推 latest）
#   C. 远端有新镜像，但本地没更新（watchtower 未运行、鉴权失败、拉取失败）
#
# 用法（在 NAS 上执行）：
#   ./scripts/check_update.sh
# 可配置环境变量：
#   IMAGE=ghcr.io/szjmhxd/webhook-hub:latest
#   WATCHTOWER_CONTAINER=<可选，留空自动识别容器名里含 watchtower 或镜像为 watchtower 的容器>
#   APP_CONTAINER=webhook-hub
#   HEALTH_URL=http://127.0.0.1:8787/api/health
#   EXPECTED_VERSION=<可选，期望的短 commit，如 git rev-parse --short HEAD>
#   GHCR_REPO=szjmhxd/webhook-hub   GHCR_TAG=latest

set -u

IMAGE="${IMAGE:-ghcr.io/szjmhxd/webhook-hub:latest}"
WATCHTOWER_CONTAINER="${WATCHTOWER_CONTAINER:-}"
APP_CONTAINER="${APP_CONTAINER:-webhook-hub}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8787/api/health}"
EXPECTED_VERSION="${EXPECTED_VERSION:-}"
GHCR_REPO="${GHCR_REPO:-szjmhxd/webhook-hub}"
GHCR_TAG="${GHCR_TAG:-latest}"

REACHABLE=0
REMOTE_DIGEST=""
LOCAL_DIGEST=""

echo "=== 1. 本地镜像与运行版本 ==="
LOCAL_REPO_DIGEST="$(docker image inspect "$IMAGE" --format '{{index .RepoDigests 0}}' 2>/dev/null || true)"
LOCAL_IMAGE_ID="$(docker image inspect "$IMAGE" --format '{{.Id}}' 2>/dev/null || true)"
LOCAL_DIGEST="${LOCAL_REPO_DIGEST#*@}"
if [ -n "$LOCAL_REPO_DIGEST" ]; then
  echo "本地镜像：${LOCAL_REPO_DIGEST}"
else
  echo "本地镜像：未找到 ${IMAGE}（可能还没拉取过）"
fi
[ -n "$LOCAL_IMAGE_ID" ] && echo "本地镜像 Id：${LOCAL_IMAGE_ID}"

RUNNING_IMAGE_ID="$(docker inspect "$APP_CONTAINER" --format '{{.Image}}' 2>/dev/null || true)"
[ -n "$RUNNING_IMAGE_ID" ] && echo "运行中容器镜像 Id：${RUNNING_IMAGE_ID}"
if [ -n "$LOCAL_IMAGE_ID" ] && [ -n "$RUNNING_IMAGE_ID" ] && [ "$LOCAL_IMAGE_ID" != "$RUNNING_IMAGE_ID" ]; then
  echo "提示：本地 latest 镜像与运行中容器不是同一个镜像（容器还没重建）"
fi

HEALTH_JSON="$(curl -fsS --max-time 5 "$HEALTH_URL" 2>/dev/null || true)"
if [ -n "$HEALTH_JSON" ]; then
  echo "健康检查：${HEALTH_JSON}"
  if [ -n "$EXPECTED_VERSION" ]; then
    echo "期望版本：${EXPECTED_VERSION}"
    case "$HEALTH_JSON" in
      *"\"version\":\"${EXPECTED_VERSION}\""*) echo "版本判断：已是最新期望版本" ;;
      *) echo "版本判断：运行版本还不是 ${EXPECTED_VERSION}（Actions 未完成或 watchtower 尚未拉新）" ;;
    esac
  fi
else
  echo "健康检查：无法访问 ${HEALTH_URL}"
fi

echo
echo "=== 2. GitHub / GHCR 网络可达性 ==="
HTTP_CODE="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 https://ghcr.io/v2/ 2>/dev/null || true)"
echo "GET https://ghcr.io/v2/ -> HTTP ${HTTP_CODE:-000}（401/200 都说明网络可达）"
if [ "$HTTP_CODE" = "401" ] || [ "$HTTP_CODE" = "200" ]; then
  REACHABLE=1
else
  echo "结论线索：可能是网络/DNS/代理问题（连不上 ghcr.io）"
fi

if [ "$REACHABLE" = "1" ]; then
  TOKEN_JSON="$(curl -fsS --max-time 10 "https://ghcr.io/token?scope=repository:${GHCR_REPO}:pull&service=ghcr.io" 2>/dev/null || true)"
  TOKEN="$(printf '%s' "$TOKEN_JSON" | sed -n 's/.*"token":"\([^"]*\)".*/\1/p')"
  if [ -z "$TOKEN" ]; then
    echo "结论线索：获取 GHCR 匿名拉取 Token 失败（网络被中断或代理问题）"
    REACHABLE=0
  else
    MANIFEST_HEADERS="$(curl -sS -D - -o /dev/null --max-time 15 \
      -H "Authorization: Bearer ${TOKEN}" \
      -H "Accept: application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.v2+json" \
      "https://ghcr.io/v2/${GHCR_REPO}/manifests/${GHCR_TAG}" 2>/dev/null || true)"
    REMOTE_CODE="$(printf '%s' "$MANIFEST_HEADERS" | awk 'toupper($1) ~ /^HTTP\// {code=$2} END {print code}')"
    REMOTE_DIGEST="$(printf '%s' "$MANIFEST_HEADERS" | tr -d '\r' | awk -F': ' 'tolower($1)=="docker-content-digest" {print $2}' | tail -1)"
    echo "GHCR 远端 ${GHCR_REPO}:${GHCR_TAG} -> HTTP ${REMOTE_CODE:-000}"
    if [ -n "$REMOTE_DIGEST" ]; then
      echo "远端 digest：${REMOTE_DIGEST}"
    fi
    if [ "${REMOTE_CODE:-000}" = "401" ] || [ "${REMOTE_CODE:-000}" = "403" ]; then
      echo "结论线索：GHCR 鉴权失败（包可能是 Private，需要在 NAS 上 docker login ghcr.io）"
    elif [ "${REMOTE_CODE:-000}" = "404" ]; then
      echo "结论线索：远端找不到该包或 tag（包名/分支构建配置有误）"
      REACHABLE=0
    elif [ "${REMOTE_CODE:-000}" != "200" ]; then
      echo "结论线索：请求 GHCR manifest 失败（HTTP ${REMOTE_CODE:-000}，网络不稳定或超时）"
      REACHABLE=0
    fi
  fi
fi

echo
echo "=== 3. watchtower 最近日志（过滤关键行）==="
# 自动识别 watchtower 容器：不写死容器名，兼容 compose 默认命名（项目名-watchtower-1）或自定义名称
if [ -z "$WATCHTOWER_CONTAINER" ]; then
  WATCHTOWER_CONTAINER="$(docker ps -a --format '{{.Names}}\t{{.Image}}\t{{.Label "com.docker.compose.service"}}' 2>/dev/null \
    | awk -F'\t' 'tolower($1) ~ /watchtower/ || tolower($2) ~ /watchtower/ || (tolower($3) == "watchtower" && $1 != "") {print $1; exit}')"
fi
if [ -n "$WATCHTOWER_CONTAINER" ] && docker ps -a --format '{{.Names}}' | grep -qx "$WATCHTOWER_CONTAINER"; then
  echo "watchtower 容器：${WATCHTOWER_CONTAINER}"
  WT_LOGS="$(docker logs "$WATCHTOWER_CONTAINER" --tail=200 2>&1 || true)"
  echo "$WT_LOGS" | grep -Ei 'no new images|found new image|pulling|stopping|creating|updating|error|failed|timeout|dial|no such host|connection refused|401|403|denied|unauthorized|tls' | tail -20 || echo "（最近 200 行没有匹配到更新/错误关键字）"
else
  echo "未找到 watchtower 容器；如确认使用其它名称，可用 WATCHTOWER_CONTAINER=<容器名> 重新运行"
fi

echo
echo "=== 4. 结论 ==="
if [ "$REACHABLE" != "1" ]; then
  echo "A. 连不上 GitHub/GHCR 或鉴权/网络异常：不是「没有新版本」。请检查 NAS 的 DNS、代理、容器网络，以及是否是 Private 包未登录。"
elif [ -z "$REMOTE_DIGEST" ]; then
  echo "无法取得远端 digest，请结合上面的 HTTP 状态码和 watchtower 日志判断。"
elif [ -z "$LOCAL_DIGEST" ] || [ "$LOCAL_DIGEST" = "<none>" ]; then
  echo "本地没有 ${IMAGE} 镜像记录，请先 docker pull ${IMAGE} 再观察。"
elif [ "$LOCAL_DIGEST" = "$REMOTE_DIGEST" ]; then
  if [ -n "$EXPECTED_VERSION" ] && [ -n "${HEALTH_JSON:-}" ]; then
    case "$HEALTH_JSON" in
      *"\"version\":\"${EXPECTED_VERSION}\""*)
        echo "已是最新：运行中的服务已是期望版本 ${EXPECTED_VERSION}，且远端 latest 与本地镜像 digest 完全一致（GitHub 上没有更新的镜像）。"
        ;;
      *)
        echo "B. GitHub/GHCR 可达，远端 latest 与本地镜像 digest 一致：GitHub 上没有更新镜像（检查 Actions 是否已完成且推的是 latest）。"
        ;;
    esac
  else
    echo "B. GitHub/GHCR 可达，远端 latest 与本地镜像 digest 完全一致：本地已是最新，GitHub 上没有更新的镜像。"
  fi
else
  APP_DIR="$(docker inspect "$APP_CONTAINER" --format '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' 2>/dev/null || true)"
  COMPOSE_FILE="${APP_DIR:-/vol1/1000/docker/webhook-hub}/docker-compose.yml"
  echo "C. 远端 digest 与本地不一致：远端有新镜像但本地未更新。"
  echo "   请检查 watchtower 日志中的错误；可先手动更新："
  echo "   docker pull ${IMAGE} && docker compose -f ${COMPOSE_FILE} up -d webhook-hub"
  if [ -n "$WATCHTOWER_CONTAINER" ]; then
    echo "   或手动触发 watchtower：docker exec ${WATCHTOWER_CONTAINER} /watchtower --run-once"
  else
    echo "   （未找到 watchtower 容器，请检查 docker-compose.yml 是否启用 watchtower）"
  fi
fi
echo
echo "补充：本地 digest=${LOCAL_DIGEST:-无} 远端 digest=${REMOTE_DIGEST:-未知}"