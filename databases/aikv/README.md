# AiKv 部署模板

本目录提供纯静态的 `AiKv` Linux (`host` 网络模式) 部署模板, 覆盖单机与集群共 5 种常见场景:

```text
databases/aikv/
├── single/      # 单机 (支持同机单开或双开)
├── cluster-6/   # 6 节点集群 (6379~6384 / Raft 16379~16384)
└── cluster-3/   # 3 节点集群 (A 套 6379~6381, B 套 6389~6391, 支持双开)
```

---

## 1. 单机部署 (`single/`)

### 部署 1 个单机 (默认 `6379`, 数据 `/var/lib/aiops/aikv-single-1`)

```sh
docker compose -p aikv-1 -f databases/aikv/single/compose.yaml up -d
docker compose -p aikv-1 -f databases/aikv/single/compose.yaml down
```

### 同机部署第 2 个单机 (`6380`, 数据 `/var/lib/aiops/aikv-single-2`)

```sh
INSTANCE=2 PORT=6380 METRICS_PORT=9191 docker compose -p aikv-2 -f databases/aikv/single/compose.yaml up -d
INSTANCE=2 PORT=6380 METRICS_PORT=9191 docker compose -p aikv-2 -f databases/aikv/single/compose.yaml down
```

*(支持通过 `AIKV_IMAGE=...` 为两个单机指定不同镜像版本做对照.)*

---

## 2. 6 节点集群 (`cluster-6/`, 对标多分片压测)

端口 `6379~6384` (Raft `16379~16384`), 数据落盘 `/var/lib/aiops/aikv-c6/node-1..6`:

```sh
docker compose -f databases/aikv/cluster-6/compose.yaml up -d
docker compose -f databases/aikv/cluster-6/compose.yaml down
```

---

## 3. 3 节点集群 (`cluster-3/`, 支持单套或同机双套)

### 启动第 1 套 3 节点集群 (`6379~6381`)

```sh
docker compose -f databases/aikv/cluster-3/compose.a.yaml up -d
docker compose -f databases/aikv/cluster-3/compose.a.yaml down
```

### 同机同时启动第 2 套 3 节点集群 (`6389~6391`, 零端口冲突)

```sh
docker compose -f databases/aikv/cluster-3/compose.b.yaml up -d
docker compose -f databases/aikv/cluster-3/compose.b.yaml down
```

---

## 4. 跨机访问与清盘说明

- **跨机访问替换通告 IP**: 仓库内静态 `.toml` 默认通告 `127.0.0.1`. 若需从其他机器直连集群, 在目标机上将对应 `.toml` 内的 `127.0.0.1` 替换为宿主机实际 IP 即可:

  ```sh
  sed -i 's/127.0.0.1/<本机IP>/g' databases/aikv/cluster-6/node-*.toml
  ```

- **清盘**: 停止对应服务后直接清理宿主机数据目录 (例如 `rm -rf /var/lib/aiops/aikv-c6/*`).
- **健康检查**:

  ```sh
  redis-cli -p 6379 PING
  redis-cli -p 6379 CLUSTER INFO
  ```
