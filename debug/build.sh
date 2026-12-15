#!/usr/bin/env bash
# 本地联调构建 AiKv 镜像 (依赖同级目录 aikv/ 与 aidb/, 并写入源码 git rev label).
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

git_rev() {
  local dir="$1" sha dirty=""
  sha="$(git -C "${dir}" rev-parse --short=8 HEAD 2>/dev/null || echo '00000000')"
  [[ -n "$(git -C "${dir}" status --porcelain 2>/dev/null || true)" ]] && dirty="-dirty"
  echo "${sha}${dirty}"
}

AIKV_REV="$(git_rev "${AIKV_DIR}")"
AIDB_REV="$(git_rev "${AIDB_DIR}")"
echo "构建 ${IMAGE}: aikv=${AIKV_REV}, aidb=${AIDB_REV}"

DOCKER_BUILDKIT=1 docker buildx build --load \
  --platform linux/amd64 \
  --build-context "aidb=${AIDB_DIR}" \
  --build-arg "AIKV_GIT_SHA1=${AIKV_REV}" \
  --build-arg "AIDB_GIT_SHA1=${AIDB_REV}" \
  -f "${DOCKERFILE}" \
  -t "${IMAGE}" \
  "${AIKV_DIR}"
