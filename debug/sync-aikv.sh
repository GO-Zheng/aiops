#!/usr/bin/env bash
# 仅供本地开发手动执行: 清理远端旧 AiKv 容器/数据/镜像后, 传输新镜像与部署模板并替换对外通告 IP
# 用法: ./debug/sync-aikv.sh [-i|--image <tag>] [user@host]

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
log_err()  { echo -e "    ${RED}[ERR]${NC} $*" >&2; exit 1; }

# ==============================================================================
# 2. 可调配置与命令行参数解析 (优先加载 aiops/.env)
# ==============================================================================
AIOPS_DIR="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -f "${AIOPS_DIR}/.env" ]]; then
  set -a; source "${AIOPS_DIR}/.env"; set +a
fi

TARGET="${BENCH_HOST:-}"
IMAGE="${AIKV_IMAGE:-aikv:dev}"
DATA_DIR="${DATA_DIR:-/var/lib/aiops}"
KEEP_DATA=0

LOCAL_AIKV_DB_DIR="${AIOPS_DIR}/databases/aikv"
REMOTE_DIR="/opt/aiops"
REMOTE_DB_DIR="${REMOTE_DIR}/databases/aikv"

usage() {
  cat <<EOF
${BOLD}用法:${NC} $(basename "$0") [选项] [user@host]

${BOLD}选项:${NC}
  ${CYAN}-i, --image <tag>${NC}   指定要传输的 AiKv 镜像标签 (默认 ${IMAGE})
  ${CYAN}--keep-data${NC}         保留远端旧数据目录, 仅更新容器镜像与模板
  ${CYAN}-h, --help${NC}          显示本帮助信息并退出

${BOLD}示例:${NC}
  $(basename "$0")                     # 使用 .env 中 BENCH_HOST 清理并同步
  $(basename "$0") -i aikv:v2          # 指定镜像标签同步
  $(basename "$0") user@host           # 显式指定目标节点
EOF
}

TARGET_SET=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    -i|--image)
      [[ $# -lt 2 ]] && log_err "--image 缺少标签参数"
      IMAGE="$2"; shift 2 ;;
    --keep-data)
      KEEP_DATA=1; shift ;;
    -h|--help)
      usage; exit 0 ;;
    -*)
      log_err "未知参数: $1 (使用 --help 查看用法)" ;;
    *)
      [[ "${TARGET_SET}" -eq 1 ]] && log_err "多余的位置参数: $1"
      TARGET="$1"; TARGET_SET=1; shift ;;
  esac
done

[[ -z "${TARGET}" ]] && log_err "未指定目标节点: 请在 .env 设置 BENCH_HOST 或传入 user@host"

# 先检查本机是否存在目标镜像, 避免把远端清掉后才发现本机没镜像
docker image inspect "${IMAGE}" >/dev/null 2>&1 || log_err "本机未找到镜像 ${IMAGE}, 请先运行 ./debug/build.sh 构建"

# 从 user@host 提取目标节点对外 IP (若未带 @ 则取整串)
HOST_IP="${TARGET#*@}"
echo -e "${BOLD}目标节点:${NC} ${CYAN}${TARGET}${NC} (${HOST_IP})  |  ${BOLD}镜像:${NC} ${CYAN}${IMAGE}${NC}  |  ${BOLD}远端目录:${NC} ${REMOTE_DB_DIR}"

# ==============================================================================
# 3. 步骤 1: 清理远端旧 AiKv 容器 (仅匹配名称含 aikv 的容器, 不碰监控 Agent)
# ==============================================================================
log_step "[1/5] 清理远端旧 AiKv 容器"
OLD_CONTAINERS="$(ssh -o BatchMode=yes "${TARGET}" "docker ps -a --format '{{.Names}}' | grep -i 'aikv' || true")"
if [[ -n "${OLD_CONTAINERS}" ]]; then
  log_info "正在移除容器:"
  echo "${OLD_CONTAINERS}" | sed 's/^/      - /'
  ssh -o BatchMode=yes "${TARGET}" "docker rm -f \$(docker ps -a --format '{{.Names}}' | grep -i 'aikv')"
  log_ok "旧 AiKv 容器已清理"
else
  log_skip "远端无运行中或残留的 AiKv 容器"
fi

# ==============================================================================
# 4. 步骤 2: 清空远端旧 AiKv 数据目录 (保留 openobserve 数据)
# ==============================================================================
log_step "[2/5] 处理远端旧 AiKv 数据目录"
if [[ "${KEEP_DATA}" -eq 1 ]]; then
  log_skip "已指定 --keep-data, 保留 ${DATA_DIR}/aikv* 数据目录"
else
  ssh -o BatchMode=yes "${TARGET}" "sh -c 'rm -rf \"\$1\"/aikv \"\$1\"/aikv-*' _ '${DATA_DIR}'"
  log_ok "已清空 ${DATA_DIR}/aikv* 旧数据"
fi

# ==============================================================================
# 5. 步骤 3: 删除远端旧同名镜像并强制导入最新镜像
# ==============================================================================
log_step "[3/5] 删除远端旧镜像并传输新镜像 ${IMAGE}"
# 强制移除远端旧同名镜像标签, 确保不会残留旧版本
ssh -o BatchMode=yes "${TARGET}" "docker rmi -f '${IMAGE}' >/dev/null 2>&1 || true"
log_info "正在流式传输新镜像 ${CYAN}${IMAGE}${NC} -> ${TARGET}..."
docker save "${IMAGE}" | ssh -o BatchMode=yes "${TARGET}" "docker load"
log_ok "新镜像导入完成: ${IMAGE}"

# ==============================================================================
# 6. 步骤 4: 同步 databases/aikv/ 模板并替换集群通告 IP 为 ${HOST_IP}
# ==============================================================================
log_step "[4/5] 同步部署模板并替换集群通告地址为 ${HOST_IP}"
ssh -o BatchMode=yes "${TARGET}" "mkdir -p '${REMOTE_DB_DIR}'"
rsync -av --delete --exclude '__pycache__' "${LOCAL_AIKV_DB_DIR}/" "${TARGET}:${REMOTE_DB_DIR}/"
# 仅修改远端副本中的 cluster-6 与 cluster-3 TOML, 保持本地公开仓零 IP
ssh -o BatchMode=yes "${TARGET}" "sh -c 'sed -i \"s/127\\.0\\.0\\.1/\$1/g\" \"\$2\"/cluster-*/*.toml' _ '${HOST_IP}' '${REMOTE_DB_DIR}'"
log_ok "模板同步完成, 远端集群通告 IP 已设为 ${HOST_IP}"

# ==============================================================================
# 7. 步骤 5: 输出常用启动指引
# ==============================================================================
log_step "[5/5] 同步完成 — 可登录目标节点按需启动"
echo -e "
    ${BOLD}登录目标节点并进入目录:${NC}
       ${YELLOW}ssh ${TARGET}${NC}
       ${YELLOW}cd ${REMOTE_DIR}${NC}

    ${BOLD}场景 A — 单机 (默认 6379 / 同机双开 6380):${NC}
       ${YELLOW}docker compose -p aikv-1 -f databases/aikv/single/compose.yaml up -d${NC}
       ${YELLOW}INSTANCE=2 PORT=6380 METRICS_PORT=9191 docker compose -p aikv-2 -f databases/aikv/single/compose.yaml up -d${NC}

    ${BOLD}场景 B — 6 节点集群 (6379~6384):${NC}
       ${YELLOW}docker compose -f databases/aikv/cluster-6/compose.yaml up -d${NC}

    ${BOLD}场景 C — 3 节点集群 (A 套 6379~6381 / B 套 6389~6391):${NC}
       ${YELLOW}docker compose -f databases/aikv/cluster-3/compose.a.yaml up -d${NC}
       ${YELLOW}docker compose -f databases/aikv/cluster-3/compose.b.yaml up -d${NC}

    ${BOLD}验证连通性:${NC}
       ${YELLOW}redis-cli -h ${HOST_IP} -p 6379 PING${NC}
       ${YELLOW}redis-cli -h ${HOST_IP} -p 6379 CLUSTER INFO${NC}"
log_sep
