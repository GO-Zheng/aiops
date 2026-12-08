# Grafana 独立监控前端部署

本目录提供与 `monitoring/openobserve/` 同级解耦的 Grafana (`grafana/grafana:13.2.1`) 独立 Compose 部署栈, 自动挂载 OpenObserve Prometheus 数据源与 6-Row `AiKv 监控总览` 仪表盘 (SlowLog 日志明细检索仍在 OpenObserve `5080` Web UI 查看).

## 快速部署步骤

以下命令均在仓库根目录 (如 `/opt/aiops`) 下执行:

1. **确保 `.env` 已配置 OpenObserve 凭据与可选 Grafana 变量**:
   - `GRAFANA_PORT`: 默认 `3000`
   - `GRAFANA_IMAGE`: 默认 `grafana/grafana:13.2.1`
   - `OPENOBSERVE_PROMETHEUS_URL`: 默认 `http://127.0.0.1:5080/api/default/prometheus` (若与 OpenObserve 不在同一宿主机, 改为实际地址)
   - `ZO_ROOT_USER_EMAIL` / `ZO_ROOT_USER_PASSWORD`: 用于数据源鉴权及 Grafana 默认 `admin` 密码

2. **创建宿主机持久化目录并启动服务**:

```sh
mkdir -p "${DATA_DIR:-/var/lib/aiops}/grafana"
docker compose --env-file .env -f monitoring/grafana/compose.yaml up -d
```

3. **访问面板**:
   - 浏览器打开 `http://<host>:3000`, 账号 `admin`, 密码为 `.env` 中的 `ZO_ROOT_USER_PASSWORD` (或 `GRAFANA_ADMIN_PASSWORD`).
   - 首页默认打开 `AiKv 监控总览` (`dashboards/aikv-overview.json`), 支持 `host_name` -> `container_name` -> `cmd` 级联筛选与 10s 自动刷新.

4. **停止服务**:

```sh
docker compose --env-file .env -f monitoring/grafana/compose.yaml down
```
