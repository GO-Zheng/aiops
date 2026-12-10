# Kvrocks 部署模板

本目录提供与 `AiKv` 对齐的 `Kvrocks` Linux (`host` 网络模式) 脱敏部署模板, 支持通过 `.env` 中的 `KVROCKS_IMAGE` 自由切换官方版与定制版镜像.

```text
databases/kvrocks/
├── single/      # 单机 (支持同机单开或双开)
└── cluster-6/   # 6 节点 3 主 3 从集群 (6379~6384)
```

---

## 1. 单机部署 (`single/`)

### 准备数据目录权限

`kvrocks` 容器默认以 UID `999` 运行, 首次启动前先创建并授权宿主机目录:

```sh
mkdir -p "${DATA_DIR:-/var/lib/aiops}/kvrocks-single-1"
chown -R 999:999 "${DATA_DIR:-/var/lib/aiops}/kvrocks-single-1"
```

### 启动与停止

```sh
docker compose --env-file .env -p kvrocks-1 -f databases/kvrocks/single/compose.yaml up -d
docker compose --env-file .env -p kvrocks-1 -f databases/kvrocks/single/compose.yaml down
```

### 同机部署第 2 个单机 (`6380`)

```sh
INSTANCE=2 PORT=6380 docker compose --env-file .env -p kvrocks-2 -f databases/kvrocks/single/compose.yaml up -d
INSTANCE=2 PORT=6380 docker compose --env-file .env -p kvrocks-2 -f databases/kvrocks/single/compose.yaml down
```

---

## 2. 6 节点集群 (`cluster-6/`, 3M3S)

端口 `6379~6384`, 数据目录 `${DATA_DIR:-/var/lib/aiops}/kvrocks-c6/node-1..6`.

1. 创建并授权数据目录:

```sh
for i in 1 2 3 4 5 6; do
  mkdir -p "${DATA_DIR:-/var/lib/aiops}/kvrocks-c6/node-${i}"
done
chown -R 999:999 "${DATA_DIR:-/var/lib/aiops}/kvrocks-c6"
```

2. 启动容器并初始化 3M3S 槽位拓扑 (`<host>` 默认 `127.0.0.1`):

```sh
docker compose --env-file .env -f databases/kvrocks/cluster-6/compose.yaml up -d
bash databases/kvrocks/cluster-6/init-cluster.sh <host>
```

3. 停止与清盘:

```sh
docker compose --env-file .env -f databases/kvrocks/cluster-6/compose.yaml down
rm -rf "${DATA_DIR:-/var/lib/aiops}/kvrocks-c6"/*
```
