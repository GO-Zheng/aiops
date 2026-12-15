#!/usr/bin/env bash
# 同步 Kvrocks 部署模板至远端压测机并检查目标镜像是否就绪
set -euo pipefail

AIOPS_DIR="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -f "${AIOPS_DIR}/.env" ]]; then
  set -a; source "${AIOPS_DIR}/.env"; set +a
fi

TARGET="${1:-${BENCH_HOST:-}}"
[[ -z "${TARGET}" ]] && { echo "错误: 请在 .env 设置 BENCH_HOST 或传入 user@host" >&2; exit 1; }

REMOTE_DB_DIR="/opt/aiops/databases/kvrocks"
ssh -o BatchMode=yes "${TARGET}" "mkdir -p '${REMOTE_DB_DIR}'"
rsync -av --delete "${AIOPS_DIR}/databases/kvrocks/" "${TARGET}:${REMOTE_DB_DIR}/"

for img in "${KVROCKS_217_IMAGE:-apache/kvrocks:2.17.0}" "${KVROCKS_306_IMAGE:-kvrocks:3.0.6}"; do
  if ssh -o BatchMode=yes "${TARGET}" "docker image inspect '${img}' >/dev/null 2>&1"; then
    echo "[OK] 远端镜像就绪: ${img}"
  else
    echo "[WARN] 远端缺少镜像: ${img}" >&2
  fi
done
