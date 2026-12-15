#!/usr/bin/env bash
# 仅供本地开发手动执行: 将 OpenObserve 服务端镜像, Compose 与仪表盘同步到监控中心机
# 用法: ./sync-oo-server.sh [-r|--run] [user@host]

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
# 2. 可调配置与命令行参数解析
# ==============================================================================
LOCAL_AIOPS_DIR="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -f "${LOCAL_AIOPS_DIR}/.env" ]]; then
  set -a; source "${LOCAL_AIOPS_DIR}/.env"; set +a
fi

TARGET="${MONITOR_HOST:-}"
AUTO_RUN=0
REMOTE_DIR="/opt/aiops"

DATA_DIR="${DATA_DIR:-/var/lib/aiops}"
OPENOBSERVE_PORT="${OPENOBSERVE_PORT:-5080}"
ZO_ROOT_USER_EMAIL="${ZO_ROOT_USER_EMAIL:-admin@example.invalid}"
ZO_ROOT_USER_PASSWORD="${ZO_ROOT_USER_PASSWORD:-ReplaceMeStrongPass#1}"
IMAGE="${OPENOBSERVE_IMAGE:-public.ecr.aws/zinclabs/openobserve:v1.2.0}"

usage() {
  cat <<EOF
${BOLD}用法:${NC} $(basename "$0") [选项] [user@host]

${BOLD}选项:${NC}
  ${CYAN}-r, --run${NC}    同步后自动启动 OpenObserve 服务端并导入仪表盘
  ${CYAN}-h, --help${NC}   显示本帮助信息并退出

${BOLD}示例:${NC}
  $(basename "$0")                      # 使用 .env 中 MONITOR_HOST 同步
  $(basename "$0") -r                   # 同步并自动拉起 OpenObserve Server + 导入仪表盘
  $(basename "$0") -r user@host
EOF
}

# 解析命令行参数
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

# ==============================================================================
# 3. 步骤 1: 先检查远端是否已有服务端镜像, 不存在才拉取并传输
# ==============================================================================
log_step "[1/4] 检查并按需同步 OpenObserve Server 镜像"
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
# 4. 步骤 2: 白名单只同步服务端所需文件
# ==============================================================================
log_step "[2/4] 同步 OpenObserve 服务端必要文件"
# 确保远端目录结构存在
ssh -o BatchMode=yes "${TARGET}" "mkdir -p '${REMOTE_DIR}/monitoring/openobserve/dashboards'"

# 只同步环境变量模板, 服务端 Compose 与仪表盘 JSON 目录
log_info "同步: .env.example"
rsync -av "${LOCAL_AIOPS_DIR}/.env.example" "${TARGET}:${REMOTE_DIR}/.env.example"

log_info "同步: monitoring/openobserve/compose.server.yaml"
rsync -av "${LOCAL_AIOPS_DIR}/monitoring/openobserve/compose.server.yaml" "${TARGET}:${REMOTE_DIR}/monitoring/openobserve/compose.server.yaml"

log_info "同步: monitoring/openobserve/dashboards/"
rsync -av --delete "${LOCAL_AIOPS_DIR}/monitoring/openobserve/dashboards/" "${TARGET}:${REMOTE_DIR}/monitoring/openobserve/dashboards/"
log_ok "服务端文件同步完成"

# ==============================================================================
# 5. 步骤 3: 在远端准备数据目录与服务端 .env
# ==============================================================================
log_step "[3/4] 在远端准备数据目录与 .env 配置"
# 创建 OpenObserve 持久化目录
ssh -o BatchMode=yes "${TARGET}" "mkdir -p '${DATA_DIR}/openobserve'"
log_ok "数据目录已就绪: ${DATA_DIR}/openobserve"

# 在本机计算 Basic Auth Header (Linux 使用 base64 -w 0 避免换行)
AUTH_B64="$(printf '%s:%s' "${ZO_ROOT_USER_EMAIL}" "${ZO_ROOT_USER_PASSWORD}" | base64 -w 0)"
OPENOBSERVE_AUTH_HEADER="Basic ${AUTH_B64}"

# 若远端 .env 不存在则自动生成; 已存在则保留不覆盖
if ssh -o BatchMode=yes "${TARGET}" "test -f '${REMOTE_DIR}/.env'"; then
  log_warn "远端 ${REMOTE_DIR}/.env 已存在, 保留原文件不覆盖"
else
  log_info "远端尚未配置 .env, 正在生成服务端配置..."
  ssh -o BatchMode=yes "${TARGET}" "cat > '${REMOTE_DIR}/.env'" <<EOF
# 由 sync-oo-server.sh 自动生成 (仅保存在远端本地, 严禁提交至仓库)
DATA_DIR=${DATA_DIR}

OPENOBSERVE_PORT=${OPENOBSERVE_PORT}
OPENOBSERVE_IMAGE=${IMAGE}

ZO_ROOT_USER_EMAIL=${ZO_ROOT_USER_EMAIL}
ZO_ROOT_USER_PASSWORD=${ZO_ROOT_USER_PASSWORD}
OPENOBSERVE_AUTH_HEADER="${OPENOBSERVE_AUTH_HEADER}"
EOF
  log_ok "已生成远端 ${REMOTE_DIR}/.env"
fi

# ==============================================================================
# 6. 步骤 4: 根据 -r/--run 决定自动拉起与导入仪表盘, 或输出手动指引
# ==============================================================================
if [[ "${AUTO_RUN}" -eq 1 ]]; then
  log_step "[4/4] 启动 OpenObserve Server 并导入仪表盘"
  # 启动服务端容器
  ssh -o BatchMode=yes "${TARGET}" "cd '${REMOTE_DIR}' && docker compose --env-file .env -f monitoring/openobserve/compose.server.yaml up -d"

  # 轮询等待 /healthz 就绪 (最多 15 秒)
  log_info "等待 OpenObserve /healthz 就绪..."
  ssh -o BatchMode=yes "${TARGET}" "for i in \$(seq 1 15); do curl -sf http://127.0.0.1:${OPENOBSERVE_PORT}/healthz >/dev/null && exit 0; sleep 1; done; exit 1"

  # 幂等导入 aikv-overview.json (先删同名旧仪表盘再 POST)
  log_info "导入仪表盘: aikv-overview.json"
  ssh -o BatchMode=yes "${TARGET}" "bash -s" <<EOF
set -e
AUTH=\$(grep '^OPENOBSERVE_AUTH_HEADER=' '${REMOTE_DIR}/.env' | cut -d= -f2- | tr -d '"')
export AUTH
python3 - <<'PY'
import json, os, urllib.request
auth = os.environ["AUTH"]
base = "http://127.0.0.1:${OPENOBSERVE_PORT}/api/default"
raw = open("${REMOTE_DIR}/monitoring/openobserve/dashboards/aikv-overview.json", encoding="utf-8").read()
title = json.loads(raw)["title"]
existing = json.loads(urllib.request.urlopen(urllib.request.Request(f"{base}/dashboards", headers={"Authorization": auth}), timeout=5).read()).get("dashboards", [])
for d in existing:
    if d.get("title") == title:
        urllib.request.urlopen(urllib.request.Request(f"{base}/dashboards/{d['dashboard_id']}", method="DELETE", headers={"Authorization": auth}), timeout=5)
urllib.request.urlopen(urllib.request.Request(f"{base}/dashboards", data=raw.encode("utf-8"), method="POST", headers={"Authorization": auth, "Content-Type": "application/json"}), timeout=8)
print("DASHBOARD_IMPORTED:", title)
PY
EOF
  log_ok "OpenObserve Server 已就绪! Web UI: ${CYAN}http://${TARGET#*@}:${OPENOBSERVE_PORT}${NC}"
else
  log_step "[4/4] 同步完成 — 请按以下指引在目标中心机手动启动"
  echo -e "
    ${BOLD}1. 登录目标中心机并启动 OpenObserve Server:${NC}
       ${YELLOW}ssh ${TARGET}${NC}
       ${YELLOW}cd ${REMOTE_DIR}${NC}
       ${YELLOW}docker compose --env-file .env -f monitoring/openobserve/compose.server.yaml up -d${NC}

    ${BOLD}2. 验证健康状态并导入仪表盘:${NC}
       ${YELLOW}curl -sf http://127.0.0.1:${OPENOBSERVE_PORT}/healthz && echo OPENOBSERVE_OK${NC}
       ${YELLOW}set -a; . ./.env; set +a${NC}
       ${YELLOW}curl -sf -X POST -H \"Authorization: \${OPENOBSERVE_AUTH_HEADER}\" -H \"Content-Type: application/json\" --data-binary @monitoring/openobserve/dashboards/aikv-overview.json http://127.0.0.1:${OPENOBSERVE_PORT}/api/default/dashboards${NC}

    ${DIM}提示: 下次可直接运行 ${NC}${CYAN}./$(basename "$0") -r ${TARGET}${NC}${DIM} 一键完成同步, 启动与仪表盘导入.${NC}"
fi
log_sep
