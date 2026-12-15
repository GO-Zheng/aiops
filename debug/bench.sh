#!/usr/bin/env bash
# 一键编排远端压测机 (BENCH_HOST) 的清理, 对齐部署, 收敛等待, v3.1-fixed 压测与监控校验
set -euo pipefail

AIOPS_DIR="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -f "${AIOPS_DIR}/.env" ]]; then
  set -a; source "${AIOPS_DIR}/.env"; set +a
fi

BENCH_HOST="${BENCH_HOST:-}"
MONITOR_HOST="${MONITOR_HOST:-}"
DATA_DIR="${DATA_DIR:-/var/lib/aiops}"
RESULTS_DIR="${BENCH_RESULTS_DIR:-/var/lib/aiops/bench-results}"
SLOT_CPUS="${SLOT_CPUS:-2}"
SLOT_MEM="${SLOT_MEM:-2g}"
SINGLE_CPUSET="${BENCH_SINGLE_CPUSET:-0-1}"
CLUSTER_CPUSETS="${BENCH_CLUSTER_CPUSETS:-0-1,2-3,4-5,6-7,8-9,10-11}"
LOAD_CPUSET="${BENCH_LOAD_CPUSET:-12-15}"
REMOTE_DIR="/opt/aiops"

usage() {
  cat <<EOF
用法:
  $(basename "$0") run <aikv|kvrocks-2.17.0|kvrocks-3.0.6> <standalone|cluster> [--out-dir DIR] [--stages CSV] [--skip-seed] [--keep-up]
  $(basename "$0") baseline [--out-dir DIR] [--skip-build] [--stages CSV]
EOF
}

die() { echo "[ERR] $*" >&2; exit 1; }
log() { echo "==> $*"; }

[[ -z "${BENCH_HOST}" ]] && die "请在 .env 中配置 BENCH_HOST"
HOST_IP="${BENCH_HOST#*@}"

resolve_engine_vars() {
  local engine="$1"
  case "${engine}" in
    aikv)
      ENG_FAMILY="aikv"
      ENG_IMAGE="${AIKV_IMAGE:-aikv:dev}"
      ;;
    kvrocks-2.17.0)
      ENG_FAMILY="kvrocks"
      ENG_IMAGE="${KVROCKS_217_IMAGE:-apache/kvrocks:2.17.0}"
      ;;
    kvrocks-3.0.6)
      ENG_FAMILY="kvrocks"
      ENG_IMAGE="${KVROCKS_306_IMAGE:-kvrocks:3.0.6}"
      ;;
    *)
      die "未知引擎: ${engine}"
      ;;
  esac
}

cleanup_remote_db() {
  ssh -o BatchMode=yes "${BENCH_HOST}" "
    set -euo pipefail
    pkill -f '[v]3\.py' >/dev/null 2>&1 || true
    pkill -f '[r]edis-benchmark' >/dev/null 2>&1 || true
    for c in \$(docker ps -a --format '{{.Names}}' | grep -E '^(aikv|kvrocks)-' || true); do
      docker rm -f \"\${c}\" >/dev/null 2>&1 || docker rm -f \"\${c}\" >/dev/null
    done
    left=\$(docker ps -a --format '{{.Names}}' | grep -E '^(aikv|kvrocks)-' || true)
    [ -z \"\${left}\" ] || { echo \"残留容器未清理: \${left}\" >&2; exit 1; }
  "
}

prepare_remote_dirs() {
  local family="$1" mode="$2"
  if [[ "${family}" == "aikv" && "${mode}" == "standalone" ]]; then
    ssh -o BatchMode=yes "${BENCH_HOST}" "rm -rf '${DATA_DIR}/aikv-single-1' && mkdir -p '${DATA_DIR}/aikv-single-1'"
  elif [[ "${family}" == "aikv" && "${mode}" == "cluster" ]]; then
    ssh -o BatchMode=yes "${BENCH_HOST}" "rm -rf '${DATA_DIR}/aikv-c6' && mkdir -p '${DATA_DIR}/aikv-c6'"
  elif [[ "${family}" == "kvrocks" && "${mode}" == "standalone" ]]; then
    ssh -o BatchMode=yes "${BENCH_HOST}" "rm -rf '${DATA_DIR}/kvrocks-single-1' && mkdir -p '${DATA_DIR}/kvrocks-single-1' && chown -R 999:999 '${DATA_DIR}/kvrocks-single-1'"
  else
    ssh -o BatchMode=yes "${BENCH_HOST}" "rm -rf '${DATA_DIR}/kvrocks-c6' && for i in 1 2 3 4 5 6; do mkdir -p '${DATA_DIR}/kvrocks-c6/node-'\$i; done && chown -R 999:999 '${DATA_DIR}/kvrocks-c6'"
  fi
}

write_cpuset_override() {
  local family="$1" mode="$2"
  local yaml="services:\n"
  if [[ "${mode}" == "standalone" ]]; then
    local svc="${family}"
    yaml+="  ${svc}:\n    cpuset: \"${SINGLE_CPUSET}\"\n"
  else
    IFS=',' read -r -a cpus_arr <<< "${CLUSTER_CPUSETS}"
    [[ "${#cpus_arr[@]}" -ne 6 ]] && die "BENCH_CLUSTER_CPUSETS 必须包含 6 段核配置: ${CLUSTER_CPUSETS}"
    for i in 1 2 3 4 5 6; do
      yaml+="  ${family}-node-${i}:\n    cpuset: \"${cpus_arr[$((i - 1))]}\"\n"
    done
  fi
  printf "%b" "${yaml}" | ssh -o BatchMode=yes "${BENCH_HOST}" "cat > /tmp/aiops-cpuset-override.yaml"
}

start_and_verify_containers() {
  local family="$1" mode="$2" image="$3"
  local compose_file project env_line expected_cpuset
  if [[ "${family}" == "aikv" && "${mode}" == "standalone" ]]; then
    compose_file="databases/aikv/single/compose.yaml"; project="aikv-1"; env_line="AIKV_IMAGE=${image}"
    CONTAINERS=("aikv-1")
  elif [[ "${family}" == "aikv" && "${mode}" == "cluster" ]]; then
    compose_file="databases/aikv/cluster-6/compose.yaml"; project="aikv-cluster-6"; env_line="AIKV_IMAGE=${image}"
    CONTAINERS=("aikv-c6-1" "aikv-c6-2" "aikv-c6-3" "aikv-c6-4" "aikv-c6-5" "aikv-c6-6")
  elif [[ "${family}" == "kvrocks" && "${mode}" == "standalone" ]]; then
    compose_file="databases/kvrocks/single/compose.yaml"; project="kvrocks-1"; env_line="KVROCKS_IMAGE=${image}"
    CONTAINERS=("kvrocks-1")
  else
    compose_file="databases/kvrocks/cluster-6/compose.yaml"; project="kvrocks-cluster-6"; env_line="KVROCKS_IMAGE=${image}"
    CONTAINERS=("kvrocks-c6-1" "kvrocks-c6-2" "kvrocks-c6-3" "kvrocks-c6-4" "kvrocks-c6-5" "kvrocks-c6-6")
  fi

  ssh -o BatchMode=yes "${BENCH_HOST}" "cd '${REMOTE_DIR}' && ${env_line} SLOT_CPUS='${SLOT_CPUS}' SLOT_MEM='${SLOT_MEM}' DATA_DIR='${DATA_DIR}' docker compose -p '${project}' -f '${compose_file}' -f /tmp/aiops-cpuset-override.yaml up -d"

  local expected_quota
  expected_quota="$(python3 -c '
import sys
cpus = int(float(sys.argv[1]) * 1_000_000_000)
raw = sys.argv[2].strip().lower()
mul = {"k": 1024, "m": 1024**2, "g": 1024**3}.get(raw[-1:], 1)
mem = int(float(raw[:-1] if mul > 1 else raw) * mul)
print(f"{cpus}|{mem}|{mem}")
' "${SLOT_CPUS}" "${SLOT_MEM}")"
  IFS=',' read -r -a cpus_arr <<< "${CLUSTER_CPUSETS}"
  for idx in "${!CONTAINERS[@]}"; do
    local cname="${CONTAINERS[$idx]}"
    expected_cpuset="$([[ "${mode}" == "standalone" ]] && echo "${SINGLE_CPUSET}" || echo "${cpus_arr[$idx]}")"
    local actual
    actual="$(ssh -o BatchMode=yes "${BENCH_HOST}" "docker inspect -f '{{.HostConfig.NanoCpus}}|{{.HostConfig.Memory}}|{{.HostConfig.MemorySwap}}|{{.HostConfig.CpusetCpus}}' '${cname}'")"
    [[ "${actual}" == "${expected_quota}|${expected_cpuset}" ]] || die "容器 ${cname} 配额未对齐: ${actual} (期望 ${expected_quota}|${expected_cpuset})"
  done
  log "物理配额与 cpuset 核对齐校验通过 (${#CONTAINERS[@]} 容器)"
}

wait_ready() {
  local family="$1" mode="$2"
  if [[ "${mode}" == "standalone" ]]; then
    ssh -o BatchMode=yes "${BENCH_HOST}" "for i in \$(seq 1 40); do redis-cli -p 6379 PING 2>/dev/null | grep -q PONG && exit 0; sleep 0.5; done; exit 1" || die "单机 6379 未就绪"
    if [[ "${family}" == "aikv" ]]; then
      ssh -o BatchMode=yes "${BENCH_HOST}" "curl -sf http://127.0.0.1:9190/metrics >/dev/null" || die "9190/metrics 不可访问"
    fi
    return 0
  fi

  if [[ "${family}" == "kvrocks" ]]; then
    ssh -o BatchMode=yes "${BENCH_HOST}" "cd '${REMOTE_DIR}' && bash databases/kvrocks/cluster-6/init-cluster.sh '${HOST_IP}'"
    sleep 2
    ssh -o BatchMode=yes "${BENCH_HOST}" "for i in \$(seq 1 20); do redis-cli -h 127.0.0.1 -p 6379 PING 2>/dev/null | grep -q PONG && exit 0; sleep 0.5; done; exit 1" || die "kvrocks 集群 6379 未就绪"
    return 0
  fi

  ssh -o BatchMode=yes "${BENCH_HOST}" "cd '${REMOTE_DIR}/databases/aikv/bench' && python3 - <<'PY'
import subprocess, time
from v3 import cluster_slots
for _ in range(90):
    info = subprocess.run(['redis-cli', '-p', '6379', 'CLUSTER', 'INFO'], capture_output=True, text=True).stdout
    if 'cluster_state:ok' in info and 'cluster_slots_ok:16384' in info:
        ranges = cluster_slots('127.0.0.1', 6379)
        owners = [p for _, _, p in ranges]
        counts = {p: owners.count(p) for p in (6379, 6380, 6381, 6382, 6383, 6384)}
        if len(owners) == 16 and max(counts.values()) - min(counts.values()) <= 1:
            print('AIKV_CLUSTER_READY', counts)
            raise SystemExit(0)
    time.sleep(0.5)
raise SystemExit('aikv cluster-6 did not converge')
PY"
  for p in 9190 9191 9192 9193 9194 9195; do
    ssh -o BatchMode=yes "${BENCH_HOST}" "curl -sf http://127.0.0.1:${p}/metrics >/dev/null" || die "${p}/metrics 不可访问"
  done
  sleep 3
}

run_one_bench() {
  local engine="$1" mode="$2" out_dir="$3" stages="$4" skip_seed="$5" keep_up="$6"
  resolve_engine_vars "${engine}"
  log "开始 ${engine} (${mode}) -> ${out_dir}"
  cleanup_remote_db
  prepare_remote_dirs "${ENG_FAMILY}" "${mode}"
  write_cpuset_override "${ENG_FAMILY}" "${mode}"
  start_and_verify_containers "${ENG_FAMILY}" "${mode}" "${ENG_IMAGE}"
  wait_ready "${ENG_FAMILY}" "${mode}"

  local img_meta digest aikv_rev aidb_rev
  img_meta="$(ssh -o BatchMode=yes "${BENCH_HOST}" "docker image inspect -f '{{.Id}}|{{if .Config.Labels}}{{index .Config.Labels \"org.wiqun.aikv.rev\"}}{{end}}|{{if .Config.Labels}}{{index .Config.Labels \"org.wiqun.aidb.rev\"}}{{end}}' '${ENG_IMAGE}'")"
  IFS='|' read -r digest aikv_rev aidb_rev <<< "${img_meta}"
  [[ "${aikv_rev}" == "<no value>" ]] && aikv_rev=""
  [[ "${aidb_rev}" == "<no value>" ]] && aidb_rev=""
  local c_csv db_cpuset
  c_csv="$(IFS=,; echo "${CONTAINERS[*]}")"
  db_cpuset="$([[ "${mode}" == "standalone" ]] && echo "${SINGLE_CPUSET}" || echo "${CLUSTER_CPUSETS}")"
  local out_json="${out_dir}/${engine}-${mode}.json"
  local out_log="${out_dir}/${engine}-${mode}.log"

  local extra=()
  [[ -n "${stages}" ]] && extra+=(--stages "${stages}")
  [[ "${skip_seed}" -eq 1 ]] && extra+=(--skip-seed)

  ssh -o BatchMode=yes "${BENCH_HOST}" "mkdir -p '${out_dir}' && rm -f /tmp/v3.rc /tmp/v3.pid && cd '${REMOTE_DIR}/databases/aikv/bench' && nohup bash -c 'set -o pipefail; python3 -u v3.py run \"${mode}\" --host 127.0.0.1 --port 6379 --engine \"${engine}\" --image \"${ENG_IMAGE}\" --image-digest \"${digest}\" --aikv-rev \"${aikv_rev}\" --aidb-rev \"${aidb_rev}\" --cpus \"${SLOT_CPUS}\" --memory \"${SLOT_MEM}\" --containers \"${c_csv}\" --db-cpuset \"${db_cpuset}\" --load-cpuset \"${LOAD_CPUSET}\" --out \"${out_json}\" ${extra[*]:-} >\"${out_log}\" 2>&1; echo \$? > /tmp/v3.rc' </dev/null >/dev/null 2>&1 & echo \$! > /tmp/v3.pid"

  local last_lines=0 cur_lines=0
  while true; do
    sleep 15
    local status
    status="$(ssh -o BatchMode=yes -o ConnectTimeout=5 "${BENCH_HOST}" "if [ -f /tmp/v3.rc ]; then echo DONE:\$(cat /tmp/v3.rc); elif [ -f /tmp/v3.pid ] && kill -0 \$(cat /tmp/v3.pid) 2>/dev/null; then echo RUN; else echo LOST; fi" 2>/dev/null || echo RETRY)"
    cur_lines="$(ssh -o BatchMode=yes -o ConnectTimeout=5 "${BENCH_HOST}" "wc -l < '${out_log}' 2>/dev/null || echo 0" 2>/dev/null || echo "${last_lines}")"
    if [[ "${cur_lines}" -gt "${last_lines}" ]]; then
      ssh -o BatchMode=yes -o ConnectTimeout=5 "${BENCH_HOST}" "sed -n '$((last_lines + 1)),${cur_lines}p' '${out_log}'" 2>/dev/null || true
      last_lines="${cur_lines}"
    fi
    case "${status}" in
      DONE:0) break ;;
      DONE:*) die "${engine} (${mode}) 失败 (${status}), 日志: ${out_log}" ;;
      LOST) die "${engine} (${mode}) 远端进程丢失, 日志: ${out_log}" ;;
    esac
  done

  if [[ "${keep_up}" -eq 0 ]]; then
    cleanup_remote_db
  fi
}

verify_monitor_ingestion() {
  [[ -z "${MONITOR_HOST}" ]] && return 0
  log "校验 ${MONITOR_HOST} OpenObserve 指标入库"
  ssh -o BatchMode=yes "${MONITOR_HOST}" "python3 - <<'PY'
import json, time, urllib.request
auth = ''
for line in open('/opt/aiops/.env'):
    if line.startswith('OPENOBSERVE_AUTH_HEADER='):
        auth = line.split('=', 1)[1].strip().strip('\"')
now = int(time.time())
for metric in ('aikv_cmd_calls_total', 'container_cpu_utilization'):
    url = f'http://127.0.0.1:5080/api/default/prometheus/api/v1/series?match[]={metric}&start={now-14400}&end={now}'
    data = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers={'Authorization': auth}), timeout=10).read()).get('data', [])
    pairs = sorted({(x.get('host_name'), x.get('container_name')) for x in data})
    print(metric, len(pairs), pairs[:12])
PY"
}

cmd="${1:-}"
shift || { usage; exit 1; }

if [[ "${cmd}" == "run" ]]; then
  engine="${1:-}"; mode="${2:-}"
  [[ -z "${engine}" || -z "${mode}" ]] && { usage; exit 1; }
  shift 2
  out_dir="${RESULTS_DIR}"; stages=""; skip_seed=0; keep_up=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --out-dir) out_dir="$2"; shift 2 ;;
      --stages) stages="$2"; shift 2 ;;
      --skip-seed) skip_seed=1; shift ;;
      --keep-up) keep_up=1; shift ;;
      *) die "未知参数: $1" ;;
    esac
  done
  run_one_bench "${engine}" "${mode}" "${out_dir}" "${stages}" "${skip_seed}" "${keep_up}"
elif [[ "${cmd}" == "baseline" ]]; then
  out_dir="${RESULTS_DIR}/baseline-v3.1"; skip_build=0; stages=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --out-dir) out_dir="$2"; shift 2 ;;
      --skip-build) skip_build=1; shift ;;
      --stages) stages="$2"; shift 2 ;;
      *) die "未知参数: $1" ;;
    esac
  done
  if [[ "${skip_build}" -eq 0 ]]; then
    "${AIOPS_DIR}/debug/build.sh"
  fi
  "${AIOPS_DIR}/debug/sync-aikv.sh"
  "${AIOPS_DIR}/debug/sync-kvrocks.sh"

  run_one_bench aikv standalone "${out_dir}" "${stages}" 0 0
  run_one_bench kvrocks-2.17.0 standalone "${out_dir}" "${stages}" 0 0
  run_one_bench kvrocks-3.0.6 standalone "${out_dir}" "${stages}" 0 0
  run_one_bench kvrocks-2.17.0 cluster "${out_dir}" "${stages}" 0 0
  run_one_bench kvrocks-3.0.6 cluster "${out_dir}" "${stages}" 0 0
  run_one_bench aikv cluster "${out_dir}" "${stages}" 0 1

  ssh -o BatchMode=yes "${BENCH_HOST}" "cd '${REMOTE_DIR}/databases/aikv/bench' &&
    python3 v3.py compare '${out_dir}/kvrocks-2.17.0-standalone.json' '${out_dir}/kvrocks-3.0.6-standalone.json' '${out_dir}/aikv-standalone.json' --out '${out_dir}/compare-standalone.md' &&
    python3 v3.py compare '${out_dir}/kvrocks-2.17.0-cluster.json' '${out_dir}/kvrocks-3.0.6-cluster.json' '${out_dir}/aikv-cluster.json' --out '${out_dir}/compare-cluster.md' &&
    python3 v3.py compare '${out_dir}/aikv-standalone.json' '${out_dir}/aikv-cluster.json' --out '${out_dir}/compare-aikv-modes.md' &&
    python3 v3.py compare '${out_dir}/kvrocks-2.17.0-standalone.json' '${out_dir}/kvrocks-2.17.0-cluster.json' --out '${out_dir}/compare-kvrocks217-modes.md' &&
    python3 v3.py compare '${out_dir}/kvrocks-3.0.6-standalone.json' '${out_dir}/kvrocks-3.0.6-cluster.json' --out '${out_dir}/compare-kvrocks306-modes.md'"
  verify_monitor_ingestion
  log "6 组固化基线完成! 结果目录: ${BENCH_HOST}:${out_dir}"
else
  usage; exit 1
fi
