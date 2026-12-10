#!/usr/bin/env bash
# 透传全部 RocksDB db_bench 参数并自动映射 --db 宿主机目录
set -euo pipefail

IMAGE="${ROCKSDB_BENCH_IMAGE:-aiops-rocksdb-bench:latest}"
HOST_DB_DIR=""
FORWARD_ARGS=()

while (($# > 0)); do
  case "$1" in
    --db=*)
      HOST_DB_DIR="${1#--db=}"
      shift
      ;;
    --db)
      HOST_DB_DIR="${2:?--db requires a directory path}"
      shift 2
      ;;
    *)
      FORWARD_ARGS+=("$1")
      shift
      ;;
  esac
done

DOCKER_ARGS=(--rm)
if [[ -n "${HOST_DB_DIR}" ]]; then
  mkdir -p "${HOST_DB_DIR}"
  ABS_DB_DIR="$(cd "${HOST_DB_DIR}" && pwd)"
  [[ "${ABS_DB_DIR}" != "/" ]] || { echo "error: --db cannot be /" >&2; exit 1; }
  PARENT_DIR="$(dirname "${ABS_DB_DIR}")"
  DB_NAME="$(basename "${ABS_DB_DIR}")"
  DOCKER_ARGS+=(-v "${PARENT_DIR}:/data")
  FORWARD_ARGS+=("--db=/data/${DB_NAME}")
fi

exec docker run "${DOCKER_ARGS[@]}" "${IMAGE}" "${FORWARD_ARGS[@]}"
