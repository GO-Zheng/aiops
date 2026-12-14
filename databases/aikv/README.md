# AiKv 部署模板

本目录提供纯静态的 `AiKv` Linux (`host` 网络模式) 部署模板, 覆盖单机与集群共 5 种常见场景. 单机与集群的 v3 压测见 [bench/README.md](./bench/README.md).

```text
databases/aikv/
├── single/      # 单机 (支持同机单开或双开)
├── cluster-6/   # 6 节点集群 (6379~6384 / Raft 16379~16384)
├── cluster-3/   # 3 节点集群 (A 套 6379~6381, B 套 6389~6391, 支持双开)
└── bench/       # 单机与集群共用的 v3 压测脚本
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

- **跨机访问替换通告 IP**: 仓库内静态 `.toml` 默认通告 `127.0.0.1`. 若需从其他机器直连集群, 只改目标机上的副本, 把对应 `.toml` 内的 `127.0.0.1` 替换为宿主机实际地址. 不要把真实地址写回仓库.

  ```sh
  sed -i 's/127.0.0.1/<本机地址>/g' databases/aikv/cluster-6/node-*.toml
  sed -i 's/127.0.0.1/<本机地址>/g' databases/aikv/cluster-3/a-node-*.toml
  ```

- **清盘**: 停止对应服务后直接清理宿主机数据目录 (例如 `rm -rf /var/lib/aiops/aikv-c6/*`). 性能测试不清空数据目录. 测量前会删除会累积的 `v3:list:*`, `v2:zadd:*`, `v2:hot:h` 和 `{v3h:*` 键, 其余已有数据保留.
- **健康检查**:

  ```sh
  redis-cli -p 6379 PING
  redis-cli -p 6379 CLUSTER INFO
  ```

  集群应看到 `cluster_state:ok` 且 `cluster_slots_ok:16384`. 刚启动时可能短暂不是这个状态, 等它恢复后再压测.

## 5. 单机与一套 3 节点集群的部署和压测

对照测量时, 单机与集群使用同一个 `aikv:dev` 镜像, 每个容器默认 `2` CPU 与 `2g` 内存. 集群对照只启动一套 3 节点集群, 使用 `cluster-3/compose.a.yaml`.

```mermaid
flowchart LR
    Build["构建 linux/amd64 镜像 aikv:dev"] --> Load["导入部署机"]
    Load --> Standalone["启动 single 单机"]
    Load --> Cluster["启动 cluster-3 A 套"]
    Standalone --> BenchS["负载机运行 v3 standalone"]
    Cluster --> BenchC["负载机运行 v3 cluster"]
    BenchS --> Compare["compare 生成对照表"]
    BenchC --> Compare
```

1. 用当前 `aidb` 与 `aikv` 源码构建 `linux/amd64` 镜像, 标签为 `aikv:dev`. 工作区里如果有 `debug/build.sh`, 可以在 `aiops/` 下执行 `./debug/build.sh`.
2. 把镜像导入部署机. 跨机传递镜像使用 `docker save aikv:dev | ssh <部署机> docker load`. 向这类部署机传文件时使用 `rsync -az` 或 `ssh <部署机> 'cat ...'`.
3. 把 `databases/aikv/` 同步到部署机. 集群模板的通告地址在部署机副本上替换.
4. 启动单机, 或只启动一套 3 节点集群:

```sh
docker compose -p aikv-1 -f databases/aikv/single/compose.yaml up -d
docker compose -f databases/aikv/cluster-3/compose.a.yaml up -d
```

5. 在负载机上按 [bench/README.md](./bench/README.md) 运行 v3. 单机使用 `standalone`, 集群使用 `cluster`.
6. 更新已有集群时, 重新导入镜像后重建容器并保留数据目录. 不要用会删除 `/var/lib/aiops/aikv*` 的同步步骤来做保留数据的更新.

单机模板未改 `sync_wal`, 因此使用默认值 `false`. 集群节点的 `RaftLogDB` 仍按多数派刷盘. 这两套默认语义不同, 对比结果时需要一起说明.
