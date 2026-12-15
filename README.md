# aiops

`aiops` 存放 `AiDb` 与 `AiKv` 源码之外的通用运维工具链, 包含监控观测栈, 部署模板与通用运维脚本. 主模板 (`monitoring/` 与 `databases/`) 面向 Linux 服务端部署; 本地 macOS / Linux Docker Desktop 单机开发与观测请使用 [local/](./local/README.md) (需启用 Docker Desktop `Enable host networking` 并使用 Named Volume).

## 安全红线

- 严禁在仓库中提交任何真实 IP 地址, 内网主机名, 硬件规格清单, 私有镜像仓库域名或真实账号凭据.
- 所有环境相关参数与凭据均通过本地 `.env` 或环境变量注入 (基于 `.env.example` 复制修改).
- 建议首次克隆后启用内置敏感信息拦截 Hook: `git config core.hooksPath .githooks`.

## 目录结构

```text
aiops/
├── .gitignore                   # 忽略本地 .env 凭据文件
├── .env.example                 # 通用环境变量占位模板
├── debug/                       # 本地联调构建 (build.sh), 远端同步 (sync-*.sh) 与 v3.1-fixed 对齐基准编排 (bench.sh)
├── databases/
│   ├── aikv/                    # AiKv 单机与 N 节点集群模板, 以及 v3.1-fixed 压测 (见 databases/aikv/README.md)
│   ├── kvrocks/                 # Kvrocks 单机与 6 节点集群对照模板 (见 databases/kvrocks/README.md)
│   └── rocksdb/                 # RocksDB 官方 db_bench 构建与运行包装 (见 databases/rocksdb/README.md)
├── local/                       # 本地单机开发与全栈监控套装 (arm64 + host 网络 + Named Volume, 见 local/README.md)
└── monitoring/
    ├── grafana/                 # Grafana 独立可视化前端与 6-Row 仪表盘 (见 monitoring/grafana/README.md)
    └── openobserve/             # OpenObserve 服务端与 OTel HostMetrics 采集栈 (见 monitoring/openobserve/README.md)
```

## 快速开始 (OpenObserve 监控栈)

完整部署与验证步骤见 [OpenObserve 部署说明](./monitoring/openobserve/README.md).

1. 复制环境变量模板并填写本地配置 (设置 `ZO_ROOT_USER_EMAIL`, `ZO_ROOT_USER_PASSWORD`, `OPENOBSERVE_AUTH_HEADER` (Linux 使用 `base64 -w 0`) 与 `HOST_NAME`, 并确认 `DATA_DIR` 宿主机路径可写):

```sh
cp .env.example .env
```

2. 启动 OpenObserve 服务端:

```sh
docker compose --env-file .env -f monitoring/openobserve/compose.server.yaml up -d
```

3. 启动宿主机指标采集 Agent (`host` 网络模式):

```sh
docker compose --env-file .env -f monitoring/openobserve/compose.agent.yaml up -d
```

## 快速开始 (数据库部署)

- **AiKv 单机 / 集群 (3 节点 & 6 节点)**: 见 [databases/aikv/README.md](./databases/aikv/README.md) (`docker compose -p aikv-1 -f databases/aikv/single/compose.yaml up -d` / `cluster-6/compose.yaml` / `cluster-3/compose.a.yaml`). 单机与集群的 `v3.1-fixed` 固定基准见 [databases/aikv/bench/README.md](./databases/aikv/bench/README.md).
- **Kvrocks 单机 / 6 节点集群**: 见 [databases/kvrocks/README.md](./databases/kvrocks/README.md) (`KVROCKS_IMAGE` 切换官方与定制镜像).
- **RocksDB `db_bench`**: 见 [databases/rocksdb/README.md](./databases/rocksdb/README.md).
- **本地单机开发与全栈观测**: 见 [local/README.md](./local/README.md).
