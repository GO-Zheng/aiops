#!/usr/bin/env bash
# 仅供本地开发手动执行: 将 OTel HostMetrics Agent 同步到被测机/加压机并接入 OpenObserve 监控中心
# 用法: ./sync-oo-agent.sh [-r|--run] [-s|--server <ip>] [user@host]

# 开启严格模式: 任一命令失败, 使用未定义变量或管道出错时立即退出
set -euo pipefail

# ==============================================================================
# 1. 彩色日志与分隔线定义
# ==============================================================================
BOLD=$'\033[1m'
DIM=$'\033[2m'
RED=$'\033[31m'
GREEN=$'\033[32m'
YELLOW=$'\033[33m'
CYAN=$'\033[36m'
NC=$'\033[0m'

# 打印分隔线与各级别日志
log_sep()  { echo -e "\n${DIM}----------------------------------------------------------------------${NC}"; }
log_step() { log_sep; echo -e "${BOLD}${CYAN}==> $*${NC}"; }
log_info() { echo -e "    $*"; }
log_ok()   { echo -e "    ${GREEN}[OK]${NC} $*"; }
log_skip() { echo -e "    ${YELLOW}[SKIP]${NC} $*"; }
log_warn() { echo -e "    ${YELLOW}[WARN]${NC} $*"; }
log_err()  { echo -e "    ${RED}[ERR]${NC} $*" >&2; exit 1; }

# ==============================================================================
# 2. 可调配置 (含监控中心 Server 信息) 与参数解析
# ==============================================================================
LOCAL_AIOPS_DIR="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -f "${LOCAL_AIOPS_DIR}/.env" ]]; then
  set -a; source "${LOCAL_AIOPS_DIR}/.env"; set +a
fi

TARGET="${BENCH_HOST:-}"
AUTO_RUN=0

SERVER_IP="${MONITOR_HOST#*@}"
SERVER_PORT="${OPENOBSERVE_PORT:-5080}"

ZO_ROOT_USER_EMAIL="${ZO_ROOT_USER_EMAIL:-admin@example.invalid}"
ZO_ROOT_USER_PASSWORD="${ZO_ROOT_USER_PASSWORD:-ReplaceMeStrongPass#1}"

REMOTE_DIR="/opt/aiops"
HOST_NAME=""
IMAGE="${OTEL_COLLECTOR_IMAGE:-otel/opentelemetry-collector-contrib:0.166.0}"

usage() {
  cat <<EOF
${BOLD}用法:${NC} $(basename "$0") [选项] [user@host]

${BOLD}选项:${NC}
  ${CYAN}-r, --run${NC}           同步并配置 .env 后, 自动在目标节点启动 OTel Agent
  ${CYAN}-s, --server <ip>${NC}   指定监控中心 OpenObserve Server IP
  ${CYAN}-h, --help${NC}          显示本帮助信息并退出

${BOLD}示例:${NC}
  $(basename "$0")                      # 使用 .env 中 BENCH_HOST / MONITOR_HOST 同步
  $(basename "$0") -r                   # 同步并在目标节点自动拉起 Agent
  $(basename "$0") -r -s <ip> user@host
EOF
}

# 解析命令行参数
TARGET_SET=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    -r|--run)
      AUTO_RUN=1; shift ;;
    -s|--server)
      [[ $# -lt 2 ]] && log_err "--server 缺少 IP 参数"
      SERVER_IP="$2"; shift 2 ;;
    -h|--help)
      usage; exit 0 ;;
    -*)
      log_err "未知参数: $1 (使用 --help 查看用法)" ;;
    *)
      [[ "${TARGET_SET}" -eq 1 ]] && log_err "多余的位置参数: $1"
      TARGET="$1"; TARGET_SET=1; shift ;;
  esac
done

[[ -z "${TARGET}" ]] && log_err "未指定采集节点: 请在 .env 设置 BENCH_HOST 或传入 user@host"
[[ -z "${SERVER_IP}" ]] && log_err "未指定监控中心 IP: 请在 .env 设置 MONITOR_HOST 或传入 -s <ip>"

OPENOBSERVE_ENDPOINT="http://${SERVER_IP}:${SERVER_PORT}/api/default"
echo -e "${BOLD}采集节点:${NC} ${CYAN}${TARGET}${NC}  |  ${BOLD}上报中心:${NC} ${CYAN}${OPENOBSERVE_ENDPOINT}${NC}  |  ${BOLD}自动启动:${NC} $([[ ${AUTO_RUN} -eq 1 ]] && echo "${GREEN}是${NC}" || echo "${YELLOW}否 (仅指引)${NC}")"

# ==============================================================================
# 3. 步骤 1: 先检查远端是否已有 Agent 镜像, 不存在才拉取并传输
# ==============================================================================
log_step "[1/4] 检查并按需同步 OTel Collector Agent 镜像"
if ssh -o BatchMode=yes "${TARGET}" "docker image inspect '${IMAGE}' >/dev/null 2>&1"; then
  log_skip "远端已存在镜像: ${BOLD}${IMAGE}${NC}"
else
  # 远端缺失时检查本机缓存, 本机也没有才执行 docker pull
  if docker image inspect "${IMAGE}" >/dev/null 2>&1; then
    log_info "本机已缓存镜像, 无需拉取: ${IMAGE}"
  else
    log_info "本机缺失, 开始拉取: ${YELLOW}${IMAGE}${NC}"
    docker pull "${IMAGE}"
  fi
  # 流式打包并导入远端 Docker
  log_info "正在传输镜像至 ${TARGET}: ${CYAN}${IMAGE}${NC}"
  docker save "${IMAGE}" | ssh -o BatchMode=yes "${TARGET}" "docker load"
  log_ok "镜像导入完成: ${IMAGE}"
fi

# ==============================================================================
# 4. 步骤 2: 白名单只同步 Agent 所需文件
# ==============================================================================
log_step "[2/4] 同步 OTel Agent 必要文件"
# 确保远端目录存在
ssh -o BatchMode=yes "${TARGET}" "mkdir -p '${REMOTE_DIR}/monitoring/openobserve'"

# 只同步环境变量模板, Agent Compose 与 Collector 配置文件
log_info "同步: .env.example"
rsync -av "${LOCAL_AIOPS_DIR}/.env.example" "${TARGET}:${REMOTE_DIR}/.env.example"

log_info "同步: monitoring/openobserve/compose.agent.yaml"
rsync -av "${LOCAL_AIOPS_DIR}/monitoring/openobserve/compose.agent.yaml" "${TARGET}:${REMOTE_DIR}/monitoring/openobserve/compose.agent.yaml"

log_info "同步: monitoring/openobserve/otel-collector.yaml"
rsync -av "${LOCAL_AIOPS_DIR}/monitoring/openobserve/otel-collector.yaml" "${TARGET}:${REMOTE_DIR}/monitoring/openobserve/otel-collector.yaml"
log_ok "Agent 文件同步完成"

# ==============================================================================
# 5. 步骤 3: 自动填写远端 .env (含 Server 地址, 鉴权 Header 与 HOST_NAME)
# ==============================================================================
log_step "[3/4] 在远端生成 Agent .env 配置"
# 若未显式指定 HOST_NAME, 自动读取目标节点的 hostname
if [[ -z "${HOST_NAME}" ]]; then
  HOST_NAME="$(ssh -o BatchMode=yes "${TARGET}" "hostname" | tr -d '[:space:]')"
fi

# 在本机计算与监控中心一致的 Basic Auth Header (Linux 使用 base64 -w 0 避免换行)
AUTH_B64="$(printf '%s:%s' "${ZO_ROOT_USER_EMAIL}" "${ZO_ROOT_USER_PASSWORD}" | base64 -w 0)"
OPENOBSERVE_AUTH_HEADER="Basic ${AUTH_B64}"

# 若远端 .env 不存在则写入 Agent 配置; 已存在则保留不覆盖
if ssh -o BatchMode=yes "${TARGET}" "test -f '${REMOTE_DIR}/.env'"; then
  log_warn "远端 ${REMOTE_DIR}/.env 已存在, 保留原文件不覆盖 (如需更新请先删除远端 .env)"
else
  log_info "远端尚未配置 .env, 正在生成 Agent 配置 (HOST_NAME=${CYAN}${HOST_NAME}${NC})..."
  ssh -o BatchMode=yes "${TARGET}" "cat > '${REMOTE_DIR}/.env'" <<EOF
# 由 sync-oo-agent.sh 自动生成 (仅保存在远端本地, 严禁提交至仓库)
OTEL_COLLECTOR_IMAGE=${IMAGE}
OPENOBSERVE_ENDPOINT=${OPENOBSERVE_ENDPOINT}
OPENOBSERVE_AUTH_HEADER="${OPENOBSERVE_AUTH_HEADER}"
HOST_NAME=${HOST_NAME}
EOF
  log_ok "已生成远端 ${REMOTE_DIR}/.env"
fi

# ==============================================================================
# 6. 步骤 4: 根据 -r/--run 决定自动拉起或输出手动指引
# ==============================================================================
if [[ "${AUTO_RUN}" -eq 1 ]]; then
  log_step "[4/4] 在远端启动 OTel Agent"
  ssh -o BatchMode=yes "${TARGET}" "cd '${REMOTE_DIR}' && docker compose --env-file .env -f monitoring/openobserve/compose.agent.yaml up -d"

  log_info "当前容器状态:"
  ssh -o BatchMode=yes "${TARGET}" "docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'"
  log_ok "Agent 已接入监控中心! 可在 ${CYAN}http://${SERVER_IP}:${SERVER_PORT}${NC} 选择 host_name=${CYAN}${HOST_NAME}${NC} 查看指标"
else
  log_step "[4/4] 同步完成 — 请按以下指引在目标节点手动启动 Agent"
  echo -e "
    ${BOLD}1. 登录目标节点并启动 OTel Agent:${NC}
       ${YELLOW}ssh ${TARGET}${NC}
       ${YELLOW}cd ${REMOTE_DIR}${NC}
       ${YELLOW}docker compose --env-file .env -f monitoring/openobserve/compose.agent.yaml up -d${NC}

    ${BOLD}2. 验证 Agent 状态与上报日志:${NC}
       ${YELLOW}docker ps${NC}
       ${YELLOW}docker logs --tail 30 aiops-hostmetrics${NC}

    ${DIM}提示: 下次可直接运行 ${NC}${CYAN}./$(basename "$0") -r ${TARGET}${NC}${DIM} 一键完成同步与接入.${NC}"
fi
log_sep
