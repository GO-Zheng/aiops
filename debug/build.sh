#!/usr/bin/env bash
# 本地联调构建 AiKv 镜像 (依赖同级目录 aikv/ 与 aidb/).
# 试验机为 x86_64, 在 arm64 Mac 上固定打 linux/amd64.
set -euo pipefail

AIOPS_DIR="$(cd "$(dirname "$0")/.." && pwd)"
WORKSPACE_DIR="$(cd "${AIOPS_DIR}/.." && pwd)"
AIKV_DIR="${WORKSPACE_DIR}/aikv"
AIDB_DIR="${WORKSPACE_DIR}/aidb"
DOCKERFILE="${AIOPS_DIR}/debug/Dockerfile"
IMAGE="${1:-aikv:dev}"

[[ -d "${AIKV_DIR}" ]]    || { echo "错误: 未找到 ${AIKV_DIR}" >&2; exit 1; }
[[ -d "${AIDB_DIR}" ]]    || { echo "错误: 未找到 ${AIDB_DIR}" >&2; exit 1; }
[[ -f "${DOCKERFILE}" ]]  || { echo "错误: 未找到 ${DOCKERFILE}" >&2; exit 1; }

DOCKER_BUILDKIT=1 docker buildx build --load \
  --platform linux/amd64 \
  --build-context "aidb=${AIDB_DIR}" \
  -f "${DOCKERFILE}" \
  -t "${IMAGE}" \
  "${AIKV_DIR}"
