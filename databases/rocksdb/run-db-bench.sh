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
      FORWARD_ARGS+=("--db=/data/db")
      shift
      ;;
    --db)
      HOST_DB_DIR="${2:?--db requires a directory path}"
      FORWARD_ARGS+=("--db=/data/db")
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
  DOCKER_ARGS+=(-v "${ABS_DB_DIR}:/data/db")
fi

exec docker run "${DOCKER_ARGS[@]}" "${IMAGE}" "${FORWARD_ARGS[@]}"
