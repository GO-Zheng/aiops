# 本地单机开发与监控观测套装

本目录提供面向本地 Docker Desktop (macOS / Linux) 的一体化开发与性能观测编排, 所有容器默认使用原生 `linux/arm64` 镜像, `network_mode: host` 与 Docker Named Volume (数据落在 Linux VM 的 ext4 块设备, 避开宿主机挂载目录的 VirtioFS I/O 偏差).

## 前提条件

1. 在 Docker Desktop 中启用 **Enable host networking** (`Settings -> Resources -> Network -> Enable host networking`) 并点击 **Apply & Restart**.
2. 确保本机 `3000` (Grafana), `5080` (OpenObserve), `6379` (AiKv), `6380` (Kvrocks), `9190` (AiKv `/metrics`) 未被其他进程占用.

## 1. 准备本地 `.env`

在 `aiops/` 目录下执行:

```sh
cp .env.example .env
```

编辑 `.env` 关键项:

- `HOST_NAME=local-dev`
- `LOCAL_PLATFORM=linux/arm64` (x86_64 本机改为 `linux/amd64`)
- `ZO_ROOT_USER_EMAIL` 与 `ZO_ROOT_USER_PASSWORD` (本地开发可保留默认占位密码)
- 生成并填入 `OPENOBSERVE_AUTH_HEADER` (macOS 与 Linux 通用):

```sh
printf 'Basic %s\n' "$(printf '%s:%s' "$ZO_ROOT_USER_EMAIL" "$ZO_ROOT_USER_PASSWORD" | base64 | tr -d '\n')"
```

## 2. 启停监控栈 (OpenObserve + Grafana + OTel Collector)

在 `aiops/` 目录下执行:

```sh
# 启动默认监控栈 (aiops-openobserve, aiops-grafana, aiops-hostmetrics)
docker compose --env-file .env -f local/compose.yaml up -d

# 访问面板
# Grafana:     http://127.0.0.1:3000  (admin / .env 中的 ZO_ROOT_USER_PASSWORD)
# OpenObserve: http://127.0.0.1:5080  (ZO_ROOT_USER_EMAIL / ZO_ROOT_USER_PASSWORD)

# 跑严肃基准前可临时暂停监控栈以减少 5s 抓取抖动
docker compose --env-file .env -f local/compose.yaml stop openobserve grafana otel-collector
```

说明: 本地 `otel-collector.yaml` 直接读取 Docker Linux VM 的 `/proc` 与 `/sys` (不挂载 `/:/hostfs:ro,rslave`), 并移除了依赖宿主机日志目录的 `file_log/aikv_slowlog`, 可完整覆盖 Grafana 的 `host_name` / `container_name` / `cmd` 级联指标与全部核心仪表盘.

## 3. 构建并启动单机 `AiKv` 与 `Kvrocks`

1. **构建本地联调版 `aikv:local` 镜像** (在工作区根目录执行, 自动使用 `.cargo/config.toml` 映射同级 `aidb/` 源码, BuildKit 缓存加速增量重编):

```sh
docker build --platform linux/arm64 -f aiops/local/Dockerfile.aikv -t aikv:local .
```

2. **拉起单机 `AiKv` (`6379` + `9190/metrics`) 或对照 `Kvrocks` (`6380`)**:

```sh
# 在 aiops/ 目录下启动监控栈 + 单机 AiKv
docker compose --env-file .env -f local/compose.yaml --profile aikv up -d

# 可选: 同步或单独启动对照单机 Kvrocks (默认 6380, 可通过 KVROCKS_PORT 覆盖)
docker compose --env-file .env -f local/compose.yaml --profile kvrocks up -d
```

3. **运行 `AiKv` 协议基准并联动本地 Grafana**:

```sh
uv run --project aikv/.agents/tests python aikv/.agents/tests/benchmark/cli.py run \
  --host 127.0.0.1 --port 6379 \
  --metrics-url http://127.0.0.1:9190/metrics \
  --grafana-url http://127.0.0.1:3000 \
  --profile smoke --label local-dev
```

## 4. 在原生 Linux 容器中运行 `AiDb` 与 `RocksDB v11.14.0` 基准对比

采用**双独立轻量镜像** (`aiops-aidb-bench:local` 与 `aiops-rocksdb-bench:v11.14.0`), 两者 `runtime` 阶段均统一基于 `debian:bookworm-slim`, 运行时将数据盘落在 Docker Named Volume (`local_bench_data:/data`) 以避开 VirtioFS I/O 偏差. `RocksDB` 镜像构建一次即可长期复用; `AiDb` 镜像通过 BuildKit 缓存实现数秒级增量重编.

在工作区根目录执行:

```sh
# 1. 一键对比 AiDb vs RocksDB v11.14.0 (首次自动构建双镜像并输出 compare 对比表)
./aiops/local/run-bench.sh --engine both --profile smoke --label local-cmp
./aiops/local/run-bench.sh --engine both --profile generic --label local-v1

# 2. 仅重测 AiDb (修改 AiDb 源码后增量重编秒级生效, --skip-build 可跳过重编)
./aiops/local/run-bench.sh --engine aidb --profile generic --scenario overwrite,readrandom --label tune
./aiops/local/run-bench.sh --engine aidb --profile business --label biz

# 3. 单独直接运行底层 db_bench 轻量镜像 (可在任意支持 Docker 的机器独立执行)
docker run --rm --platform linux/arm64 aiops-rocksdb-bench:v11.14.0 --benchmarks=fillseq --num=1000 --db=/tmp/probe
docker run --rm --platform linux/arm64 aiops-aidb-bench:local --benchmarks=fillseq --num=1000 --db=/tmp/probe
```

## 5. 停止与清理数据卷

```sh
# 仅停止容器 (保留监控与数据卷, 下次可秒级恢复)
docker compose --env-file .env -f local/compose.yaml --profile aikv --profile kvrocks stop

# 移除容器 (保留 Named Volume 数据)
docker compose --env-file .env -f local/compose.yaml --profile aikv --profile kvrocks down

# 如需彻底清空本地监控与基准测试数据卷
docker compose --env-file .env -f local/compose.yaml --profile aikv --profile kvrocks down -v
docker volume rm local_bench_data 2>/dev/null || true
```
