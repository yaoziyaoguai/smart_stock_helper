#!/usr/bin/env bash
# 阿里云 ECS 观市单容器原子发布与失败自动回滚脚本（仅替换镜像，绝不覆盖持久化数据目录）。
set -euo pipefail
umask 077

: "${RELEASE_SHA:?请提供 RELEASE_SHA}"
PROJECT_PATH="${PROJECT_PATH:-/root/work_space/smart_stock_helper}"
GUANSHI_DATA_DIR="${GUANSHI_DATA_DIR:-/opt/guanshi/data}"
GUANSHI_BACKUP_DIR="${GUANSHI_BACKUP_DIR:-/root/work_space/backups/guanshi}"
GUANSHI_PORT="${GUANSHI_PORT:-8765}"
GUANSHI_PUBLIC_ORIGIN="${GUANSHI_PUBLIC_ORIGIN:-https://stock.wangjinkun333.me}"
GUANSHI_AFTER="${GUANSHI_AFTER:-20:30}"
CONTAINER_NAME="${CONTAINER_NAME:-guanshi_prod}"
IMAGE_TAG="guanshi:release-${RELEASE_SHA}"

mkdir -p "$GUANSHI_DATA_DIR" "$GUANSHI_BACKUP_DIR"
chown 1000:1000 "$GUANSHI_DATA_DIR"
for f in personal.sqlite3 personal.sqlite3-wal personal.sqlite3-shm research.sqlite3 research.sqlite3-wal research.sqlite3-shm llm_providers.json; do
  if [[ -e "${GUANSHI_DATA_DIR}/${f}" ]]; then
    chown 1000:1000 "${GUANSHI_DATA_DIR}/${f}"
  fi
done
if [[ -f "${GUANSHI_DATA_DIR}/llm_providers.json" ]]; then
  chmod 600 "${GUANSHI_DATA_DIR}/llm_providers.json"
fi

# 1. 候选镜像断网启动前校验，未通过绝不触碰线上容器。
docker image inspect "$IMAGE_TAG" >/dev/null
docker run --rm --network none --entrypoint python "$IMAGE_TAG" -c \
  "import guanshi, live_http, llm_provider; assert live_http.parse_public_origin('${GUANSHI_PUBLIC_ORIGIN}') is not None"

# 2. 记录当前线上镜像用于失败自动回滚，并在停服前对 personal.sqlite3 做在线热备份。
PREVIOUS_IMAGE="$(docker inspect -f '{{.Config.Image}}' "$CONTAINER_NAME" 2>/dev/null || true)"
if [[ -f "${GUANSHI_DATA_DIR}/personal.sqlite3" ]]; then
  stamp="$(date +%Y%m%d-%H%M%S)"
  backup_file="${GUANSHI_BACKUP_DIR}/personal-${stamp}.sqlite3"
  python3 - "${GUANSHI_DATA_DIR}/personal.sqlite3" "$backup_file" <<'PY'
import sqlite3, sys
src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(src_path, timeout=30)
dst = sqlite3.connect(dst_path)
try:
    src.backup(dst)
finally:
    dst.close()
    src.close()
PY
  chmod 600 "$backup_file"
  # 仅保留最近 14 份发版前备份。
  ls -1t "${GUANSHI_BACKUP_DIR}"/personal-*.sqlite3 2>/dev/null | tail -n +15 | xargs -r rm -f
fi

start_container() {
  local target_image="$1"
  docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
  docker run -d \
    --name "$CONTAINER_NAME" \
    --restart unless-stopped \
    -p "127.0.0.1:${GUANSHI_PORT}:8765" \
    -v "${GUANSHI_DATA_DIR}:/data" \
    -e "TZ=Asia/Shanghai" \
    -e "GUANSHI_PUBLIC_ORIGIN=${GUANSHI_PUBLIC_ORIGIN}" \
    "$target_image" \
    serve --host 0.0.0.0 --port 8765 --after "$GUANSHI_AFTER" >/dev/null
}

wait_healthy() {
  local attempt
  for attempt in $(seq 1 30); do
    if python3 - "$GUANSHI_PORT" <<'PY'
import json, sys, urllib.request
port = sys.argv[1]
for ep in ("/api/status", "/api/health"):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{ep}", timeout=3) as r:
        assert r.status == 200
        json.loads(r.read())
PY
    then
      return 0
    fi
    sleep 1
  done
  return 1
}

rollback() {
  echo "新版本探活失败，开始自动回滚..." >&2
  docker logs --tail=80 "$CONTAINER_NAME" >&2 || true
  if [[ -n "$PREVIOUS_IMAGE" ]] && docker image inspect "$PREVIOUS_IMAGE" >/dev/null 2>&1; then
    start_container "$PREVIOUS_IMAGE"
    if wait_healthy; then
      echo "已回滚并恢复旧版本镜像：${PREVIOUS_IMAGE}" >&2
    else
      echo "回滚后旧版本仍未就绪，请人工排查" >&2
    fi
  fi
  exit 1
}

# 3. 优雅停止旧容器（等待 SQLite 事务落盘），启动新版本并探活。
if docker ps -q --filter "name=^/${CONTAINER_NAME}$" | grep -q .; then
  docker stop -t 20 "$CONTAINER_NAME" >/dev/null || true
fi

if ! start_container "$IMAGE_TAG" || ! wait_healthy; then
  rollback
fi

mkdir -p "$PROJECT_PATH"
printf '%s\n' "$RELEASE_SHA" > "${PROJECT_PATH}/.last-successful-release"

# 4. 清理旧 release 镜像（保留当前与最近 2 个历史版本以便手工回退）。
keep_regex="^(${IMAGE_TAG}|${PREVIOUS_IMAGE:-__none__})$"
docker images --format '{{.Repository}}:{{.Tag}}' 'guanshi' \
  | grep '^guanshi:release-' \
  | grep -Ev "$keep_regex" \
  | tail -n +3 \
  | xargs -r docker rmi -f >/dev/null 2>&1 || true

echo "观市发布成功：${IMAGE_TAG}（127.0.0.1:${GUANSHI_PORT}，公开来源 ${GUANSHI_PUBLIC_ORIGIN}）"
