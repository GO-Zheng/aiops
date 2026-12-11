#!/usr/bin/env bash
# 基于双独立轻量镜像运行 AiDb 与 RocksDB v11.14.0 基准测试并自动横向对比
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WORKSPACE_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
BENCH_DIR="${WORKSPACE_DIR}/aidb/.agents/tests/benchmark"

if [[ ! -d "${BENCH_DIR}" ]]; then
  echo "error: benchmark dir not found at ${BENCH_DIR}" >&2
  exit 1
fi

detect_platform() {
  case "$(uname -m)" in
    x86_64|amd64) echo "linux/amd64" ;;
    arm64|aarch64) echo "linux/arm64" ;;
    *) echo "linux/amd64" ;;
  esac
}
PLATFORM="${LOCAL_PLATFORM:-$(detect_platform)}"
AIDB_IMAGE="${LOCAL_AIDB_BENCH_IMAGE:-aiops-aidb-bench:local}"
ROCKSDB_IMAGE="${LOCAL_ROCKSDB_BENCH_IMAGE:-aiops-rocksdb-bench:v11.14.0}"

ENGINE="both"
PROFILE="smoke"
SCENARIO=""
LABEL="local"
CLEANUP="auto"
SKIP_BUILD=0
REBUILD_ROCKSDB=0
EXTRA_ARGS=()

while (($# > 0)); do
  case "$1" in
    --engine)
      ENGINE="${2:?--engine requires aidb|rocksdb|both}"
      shift 2
      ;;
    --engine=*)
      ENGINE="${1#--engine=}"
      shift
      ;;
    --profile)
      PROFILE="${2:?--profile requires smoke|generic|business}"
      shift 2
      ;;
    --profile=*)
      PROFILE="${1#--profile=}"
      shift
      ;;
    --scenario)
      SCENARIO="${2:?--scenario requires value}"
      shift 2
      ;;
    --scenario=*)
      SCENARIO="${1#--scenario=}"
      shift
      ;;
    --label)
      LABEL="${2:?--label requires value}"
      shift 2
      ;;
    --label=*)
      LABEL="${1#--label=}"
      shift
      ;;
    --cleanup)
      CLEANUP="${2:?--cleanup requires auto|none}"
      shift 2
      ;;
    --cleanup=*)
      CLEANUP="${1#--cleanup=}"
      shift
      ;;
    --skip-build)
      SKIP_BUILD=1
      shift
      ;;
    --rebuild-rocksdb)
      REBUILD_ROCKSDB=1
      shift
      ;;
    *)
      EXTRA_ARGS+=("$1")
      shift
      ;;
  esac
done

case "${ENGINE}" in
  aidb|rocksdb|both) ;;
  *)
    echo "error: unsupported --engine '${ENGINE}' (expected aidb|rocksdb|both)" >&2
    exit 1
    ;;
esac

if [[ "${ENGINE}" == "both" && "${PROFILE}" == "business" ]]; then
  echo "error: --profile business is only supported with --engine aidb" >&2
  exit 1
fi

if [[ ("${ENGINE}" == "aidb" || "${ENGINE}" == "both") && "${SKIP_BUILD}" -eq 0 ]]; then
  echo "[BUILD] ${AIDB_IMAGE} (${PLATFORM})"
  docker build --platform "${PLATFORM}" \
    -f "${SCRIPT_DIR}/Dockerfile.aidb-bench" \
    -t "${AIDB_IMAGE}" \
    "${WORKSPACE_DIR}"
fi

if [[ "${ENGINE}" == "rocksdb" || "${ENGINE}" == "both" ]]; then
  if [[ "${REBUILD_ROCKSDB}" -eq 1 ]] || ! docker image inspect "${ROCKSDB_IMAGE}" >/dev/null 2>&1; then
    echo "[BUILD] ${ROCKSDB_IMAGE} (${PLATFORM})"
    docker build --platform "${PLATFORM}" \
      -f "${SCRIPT_DIR}/Dockerfile.rocksdb-bench" \
      -t "${ROCKSDB_IMAGE}" \
      "${WORKSPACE_DIR}"
  fi
fi

LAST_RAW_JSON=""

run_one() {
  local engine="$1"
  local image="$2"
  local run_label="$3"
  local tmp_out
  tmp_out="$(mktemp)"

  local args=(
    /work/.agents/tests/benchmark/cli.py run
    --engine "${engine}"
    --engine-bin /usr/local/bin/db_bench
    --db-dir "/data/${engine}"
    --profile "${PROFILE}"
    --label "${run_label}"
    --cleanup "${CLEANUP}"
  )
  if [[ -n "${SCENARIO}" ]]; then
    args+=(--scenario "${SCENARIO}")
  fi
  if [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; then
    args+=("${EXTRA_ARGS[@]}")
  fi

  echo "[RUN] engine=${engine} image=${image} profile=${PROFILE} label=${run_label}"
  local rc=0
  docker run --rm \
    --platform "${PLATFORM}" \
    --entrypoint python3 \
    -v "${BENCH_DIR}:/work/.agents/tests/benchmark" \
    -v local_bench_data:/data \
    "${image}" \
    "${args[@]}" | tee "${tmp_out}" || rc=$?

  if [[ "${rc}" -ne 0 ]]; then
    rm -f "${tmp_out}"
    return "${rc}"
  fi

  local raw_line
  raw_line="$(grep '^\[RAW\]' "${tmp_out}" | tail -n 1 | awk '{print $2}' || true)"
  rm -f "${tmp_out}"
  if [[ -n "${raw_line}" ]]; then
    LAST_RAW_JSON="${BENCH_DIR}/reports/raw/$(basename "${raw_line}")"
  else
    LAST_RAW_JSON=""
  fi
}

if [[ "${ENGINE}" == "aidb" ]]; then
  run_one "aidb" "${AIDB_IMAGE}" "${LABEL}"
elif [[ "${ENGINE}" == "rocksdb" ]]; then
  run_one "rocksdb" "${ROCKSDB_IMAGE}" "${LABEL}"
else
  run_one "aidb" "${AIDB_IMAGE}" "${LABEL}-aidb"
  aidb_json="${LAST_RAW_JSON}"
  run_one "rocksdb" "${ROCKSDB_IMAGE}" "${LABEL}-rocksdb"
  rocksdb_json="${LAST_RAW_JSON}"
  if [[ -n "${aidb_json}" && -n "${rocksdb_json}" ]]; then
    echo "=== Compare: AiDb vs RocksDB ==="
    docker run --rm \
      --platform "${PLATFORM}" \
      --entrypoint python3 \
      -v "${BENCH_DIR}:/work/.agents/tests/benchmark:ro" \
      "${AIDB_IMAGE}" \
      /work/.agents/tests/benchmark/cli.py compare \
      "/work/.agents/tests/benchmark/reports/raw/$(basename "${aidb_json}")" \
      "/work/.agents/tests/benchmark/reports/raw/$(basename "${rocksdb_json}")"
  fi
fi
