#!/usr/bin/env bash
# 阿里云 ECS 观市单容器原子发布与失败自动回滚脚本（支持 PostgreSQL 优先 + 兼容旧 SQLite 热备）。
set -euo pipefail
umask 077

: "${RELEASE_SHA:?请提供 RELEASE_SHA}"
[[ "$RELEASE_SHA" =~ ^[a-zA-Z0-9._-]+$ ]] || { echo "RELEASE_SHA 包含非法字符" >&2; exit 1; }
PROJECT_PATH="${PROJECT_PATH:-/root/work_space/smart_stock_helper}"
GUANSHI_DATA_DIR="${GUANSHI_DATA_DIR:-/opt/guanshi/data}"
GUANSHI_ENV_FILE="${GUANSHI_ENV_FILE:-/opt/guanshi/guanshi.env}"
GUANSHI_BACKUP_DIR="${GUANSHI_BACKUP_DIR:-/root/work_space/backups/guanshi}"
GUANSHI_PORT="${GUANSHI_PORT:-8765}"
GUANSHI_PUBLIC_ORIGIN="${GUANSHI_PUBLIC_ORIGIN:-https://stock.wangjinkun333.me}"
GUANSHI_AFTER="${GUANSHI_AFTER:-20:30}"
GUANSHI_DOCKER_NETWORK="${GUANSHI_DOCKER_NETWORK:-}"
PG_CONTAINER_NAME="${PG_CONTAINER_NAME:-postgres_prod}"
PG_DUMP_USER="${PG_DUMP_USER:-payload_prod}"
PG_DUMP_DB="${PG_DUMP_DB:-guanshi_prod}"
CONTAINER_NAME="${CONTAINER_NAME:-guanshi_prod}"
IMAGE_TAG="guanshi:release-${RELEASE_SHA}"
GUANSHI_KEEP_BACKUPS="${GUANSHI_KEEP_BACKUPS:-4}"
GUANSHI_KEEP_HISTORY_IMAGES="${GUANSHI_KEEP_HISTORY_IMAGES:-1}"

[[ "$GUANSHI_KEEP_BACKUPS" =~ ^[1-9][0-9]*$ ]] || { echo "GUANSHI_KEEP_BACKUPS 必须是正整数" >&2; exit 1; }
[[ "$GUANSHI_KEEP_HISTORY_IMAGES" =~ ^[0-9]+$ ]] || { echo "GUANSHI_KEEP_HISTORY_IMAGES 必须是非负整数" >&2; exit 1; }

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

# 从 /opt/guanshi/guanshi.env 读取非敏感部署选项（如 GUANSHI_DOCKER_NETWORK），绝不打印文件内容。
if [[ -f "$GUANSHI_ENV_FILE" ]]; then
  chmod 600 "$GUANSHI_ENV_FILE"
  if [[ -z "$GUANSHI_DOCKER_NETWORK" ]]; then
    env_net="$(grep -E '^GUANSHI_DOCKER_NETWORK=' "$GUANSHI_ENV_FILE" | tail -n 1 | cut -d= -f2- | tr -d '"' | tr -d "'" || true)"
    if [[ -n "$env_net" ]]; then
      GUANSHI_DOCKER_NETWORK="$env_net"
    fi
  fi
fi

# 1. 候选镜像断网启动前校验，未通过绝不触碰线上容器（通过环境变量传参，禁止脚本插值）。
docker image inspect "$IMAGE_TAG" >/dev/null
docker run --rm --network none -e "GUANSHI_PUBLIC_ORIGIN=${GUANSHI_PUBLIC_ORIGIN}" --entrypoint python "$IMAGE_TAG" -c \
  "import os, db_backend, auth_service, guanshi, live_http, llm_provider, quant_auto, wb_analytics, research_eval, today_brief, hithink_daily, hithink_index, pyarrow.parquet
from periodic_review import simulation, report, answer, parameters
from workday_experiment import report as experiment_report
assert live_http.parse_public_origin(os.environ['GUANSHI_PUBLIC_ORIGIN']) is not None"

# 2. 记录当前线上镜像用于失败自动回滚，并在停服前对 PostgreSQL（或旧 SQLite）做热备份。
PREVIOUS_IMAGE="$(docker inspect -f '{{.Config.Image}}' "$CONTAINER_NAME" 2>/dev/null || true)"
stamp="$(date +%Y%m%d-%H%M%S)"

if [[ -f "$GUANSHI_ENV_FILE" ]] && grep -qE '^DATABASE_URL=' "$GUANSHI_ENV_FILE"; then
  if docker ps -q --filter "name=^/${PG_CONTAINER_NAME}$" | grep -q .; then
    pg_backup="${GUANSHI_BACKUP_DIR}/guanshi-pg-${stamp}.dump"
    pg_backup_tmp="${pg_backup}.tmp"
    trap 'rm -f "$pg_backup_tmp"' EXIT
    docker exec "$PG_CONTAINER_NAME" pg_dump -U "$PG_DUMP_USER" -Fc "$PG_DUMP_DB" > "$pg_backup_tmp"
    test -s "$pg_backup_tmp"
    chmod 600 "$pg_backup_tmp"
    mv "$pg_backup_tmp" "$pg_backup"
    trap - EXIT
    ls -1t "${GUANSHI_BACKUP_DIR}"/guanshi-pg-*.dump 2>/dev/null | tail -n +"$((GUANSHI_KEEP_BACKUPS + 1))" | xargs -r rm -f
  elif [[ "${ALLOW_SKIP_PG_BACKUP:-0}" != "1" ]]; then
    echo "检测到 DATABASE_URL 但未找到运行中的 PostgreSQL 容器 ${PG_CONTAINER_NAME}，已中止发布防止无备份切流（若使用外部 RDS 请先完成快照并设置 ALLOW_SKIP_PG_BACKUP=1）" >&2
    exit 1
  fi
elif [[ -f "${GUANSHI_DATA_DIR}/personal.sqlite3" ]]; then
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
  ls -1t "${GUANSHI_BACKUP_DIR}"/personal-*.sqlite3 2>/dev/null | tail -n +"$((GUANSHI_KEEP_BACKUPS + 1))" | xargs -r rm -f
fi

start_container() {
  local target_image="$1"
  local extra_args=()
  if [[ -f "$GUANSHI_ENV_FILE" ]]; then
    extra_args+=(--env-file "$GUANSHI_ENV_FILE")
  fi
  if [[ -n "$GUANSHI_DOCKER_NETWORK" ]]; then
    extra_args+=(--network "$GUANSHI_DOCKER_NETWORK")
  fi
  docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
  docker run -d \
    --name "$CONTAINER_NAME" \
    --restart unless-stopped \
    -p "127.0.0.1:${GUANSHI_PORT}:8765" \
    -v "${GUANSHI_DATA_DIR}:/data" \
    "${extra_args[@]}" \
    -e "TZ=Asia/Shanghai" \
    -e "GUANSHI_AUTH_REQUIRED=1" \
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
headers = {"Host": "127.0.0.1:8765"}
with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/livez", headers=headers), timeout=3) as r:
    assert r.status == 200
    assert json.loads(r.read()).get("ok") is True
with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/auth/session", headers=headers), timeout=3) as r:
    assert r.status == 200
    sess = json.loads(r.read())
    assert "authenticated" in sess
    assert sess.get("auth_required") is True
PY
    then
      return 0
    fi
    sleep 1
  done
  return 1
}

wait_rollback_healthy() {
  local attempt
  for attempt in $(seq 1 30); do
    if python3 - "$GUANSHI_PORT" <<'PY'
import json, sys, urllib.error, urllib.request
port = sys.argv[1]
headers = {"Host": "127.0.0.1:8765"}
for ep in ("/api/livez", "/api/status"):
    try:
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}{ep}", headers=headers), timeout=3) as r:
            if r.status == 200:
                json.loads(r.read())
                raise SystemExit(0)
    except urllib.error.HTTPError:
        continue
raise SystemExit(1)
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
    if wait_rollback_healthy; then
      echo "已回滚并恢复旧版本镜像：${PREVIOUS_IMAGE}" >&2
    else
      echo "回滚后旧版本仍未就绪，请人工排查" >&2
    fi
  fi
  exit 1
}

# 3. 优雅停止旧容器，启动新版本并探活。
if docker ps -q --filter "name=^/${CONTAINER_NAME}$" | grep -q .; then
  docker stop -t 20 "$CONTAINER_NAME" >/dev/null || true
fi

if ! start_container "$IMAGE_TAG" || ! wait_healthy; then
  rollback
fi

mkdir -p "$PROJECT_PATH"
printf '%s\n' "$RELEASE_SHA" > "${PROJECT_PATH}/.last-successful-release"

# 4. 清理旧 release 镜像（默认保留当前与最近 1 个历史版本以便手工回退，且必保留 PREVIOUS_IMAGE）。
keep_extra="$GUANSHI_KEEP_HISTORY_IMAGES"
if [[ -n "$PREVIOUS_IMAGE" && "$PREVIOUS_IMAGE" != "$IMAGE_TAG" && "$PREVIOUS_IMAGE" == guanshi:release-* && "$keep_extra" -gt 0 ]]; then
  keep_extra=$((keep_extra - 1))
fi
keep_args=(-e "$IMAGE_TAG")
if [[ -n "$PREVIOUS_IMAGE" ]]; then
  keep_args+=(-e "$PREVIOUS_IMAGE")
fi
docker images --format '{{.Repository}}:{{.Tag}}' 'guanshi' \
  | grep '^guanshi:release-' \
  | grep -Fvx "${keep_args[@]}" \
  | tail -n +"$((keep_extra + 1))" \
  | xargs -r docker rmi -f >/dev/null 2>&1 || true

echo "观市发布成功：${IMAGE_TAG}（127.0.0.1:${GUANSHI_PORT}，公开来源 ${GUANSHI_PUBLIC_ORIGIN}）"
