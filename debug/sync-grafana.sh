#!/usr/bin/env bash
# 仅供本地开发手动执行: 将 Grafana 镜像, Compose, 数据源与仪表盘同步到监控中心机
# 用法: ./sync-grafana.sh [-r|--run] [user@host]

set -euo pipefail

BOLD=$'\033[1m'
DIM=$'\033[2m'
RED=$'\033[31m'
GREEN=$'\033[32m'
YELLOW=$'\033[33m'
CYAN=$'\033[36m'
NC=$'\033[0m'

log_sep()  { echo -e "\n${DIM}----------------------------------------------------------------------${NC}"; }
log_step() { log_sep; echo -e "${BOLD}${CYAN}==> $*${NC}"; }
log_info() { echo -e "    $*"; }
log_ok()   { echo -e "    ${GREEN}[OK]${NC} $*"; }
log_skip() { echo -e "    ${YELLOW}[SKIP]${NC} $*"; }
log_err()  { echo -e "    ${RED}[ERR]${NC} $*" >&2; exit 1; }

LOCAL_AIOPS_DIR="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -f "${LOCAL_AIOPS_DIR}/.env" ]]; then
  set -a; source "${LOCAL_AIOPS_DIR}/.env"; set +a
fi

TARGET="${MONITOR_HOST:-}"
AUTO_RUN=0
REMOTE_DIR="/opt/aiops"
DATA_DIR="${DATA_DIR:-/var/lib/aiops}"
GRAFANA_PORT="${GRAFANA_PORT:-3000}"
IMAGE="${GRAFANA_IMAGE:-grafana/grafana:13.2.1}"

usage() {
  cat <<EOF
${BOLD}用法:${NC} $(basename "$0") [选项] [user@host]

${BOLD}选项:${NC}
  ${CYAN}-r, --run${NC}    同步后自动拉起 Grafana 服务并等待就绪
  ${CYAN}-h, --help${NC}   显示本帮助信息并退出

${BOLD}示例:${NC}
  $(basename "$0")                      # 使用 .env 中 MONITOR_HOST 同步
  $(basename "$0") -r                   # 同步并自动拉起 Grafana
  $(basename "$0") -r user@host
EOF
}

TARGET_SET=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    -r|--run)  AUTO_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    -*)        log_err "未知参数: $1 (使用 --help 查看用法)" ;;
    *)
      [[ "${TARGET_SET}" -eq 1 ]] && log_err "多余的位置参数: $1"
      TARGET="$1"; TARGET_SET=1; shift
      ;;
  esac
done

[[ -z "${TARGET}" ]] && log_err "未指定监控中心节点: 请在 .env 设置 MONITOR_HOST 或传入 user@host"

echo -e "${BOLD}目标中心机:${NC} ${CYAN}${TARGET}${NC}  |  ${BOLD}远端目录:${NC} ${REMOTE_DIR}  |  ${BOLD}自动启动:${NC} $([[ ${AUTO_RUN} -eq 1 ]] && echo "${GREEN}是${NC}" || echo "${YELLOW}否 (仅指引)${NC}")"

log_step "[1/4] 检查并按需同步 Grafana 镜像 (${IMAGE})"
if ssh -o BatchMode=yes "${TARGET}" "docker image inspect '${IMAGE}' >/dev/null 2>&1"; then
  log_skip "远端已存在镜像: ${BOLD}${IMAGE}${NC}"
else
  if docker image inspect "${IMAGE}" >/dev/null 2>&1; then
    log_info "本机已缓存镜像, 无需拉取: ${IMAGE}"
  else
    log_info "本机缺失, 开始拉取: ${YELLOW}${IMAGE}${NC}"
    docker pull "${IMAGE}"
  fi
  log_info "正在传输镜像至 ${TARGET}: ${CYAN}${IMAGE}${NC}"
  docker save "${IMAGE}" | ssh -o BatchMode=yes "${TARGET}" "docker load"
  log_ok "镜像导入完成: ${IMAGE}"
fi

log_step "[2/4] 同步 Grafana Compose, Provisioning 与仪表盘"
ssh -o BatchMode=yes "${TARGET}" "mkdir -p '${REMOTE_DIR}/monitoring/grafana'"
rsync -av --delete "${LOCAL_AIOPS_DIR}/monitoring/grafana/" "${TARGET}:${REMOTE_DIR}/monitoring/grafana/"
log_ok "Grafana 配置与仪表盘同步完成"

log_step "[3/4] 检查远端数据目录与 .env 配置"
ssh -o BatchMode=yes "${TARGET}" "mkdir -p '${DATA_DIR}/grafana'"
log_ok "数据目录已就绪: ${DATA_DIR}/grafana"
if ! ssh -o BatchMode=yes "${TARGET}" "test -f '${REMOTE_DIR}/.env'"; then
  log_err "远端缺失 ${REMOTE_DIR}/.env, 请先运行 ./sync-oo-server.sh 初始化 OpenObserve 与 .env"
fi
log_ok "远端 ${REMOTE_DIR}/.env 已就绪"

if [[ "${AUTO_RUN}" -eq 1 ]]; then
  log_step "[4/4] 启动 Grafana 并等待健康检查"
  ssh -o BatchMode=yes "${TARGET}" "cd '${REMOTE_DIR}' && docker compose --env-file .env -f monitoring/grafana/compose.yaml up -d"
  log_info "等待 Grafana /api/health 就绪..."
  ssh -o BatchMode=yes "${TARGET}" "for i in \$(seq 1 20); do curl -sf http://127.0.0.1:${GRAFANA_PORT}/api/health >/dev/null && exit 0; sleep 1; done; exit 1"
  log_ok "Grafana 已就绪! Web UI: ${CYAN}http://${TARGET#*@}:${GRAFANA_PORT}${NC}"
else
  log_step "[4/4] 同步完成 — 请按以下指引在目标中心机手动启动"
  echo -e "
    ${YELLOW}ssh ${TARGET}${NC}
    ${YELLOW}cd ${REMOTE_DIR} && docker compose --env-file .env -f monitoring/grafana/compose.yaml up -d${NC}"
fi
log_sep
