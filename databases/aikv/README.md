# AiKv 部署模板

本目录提供纯静态的 `AiKv` Linux (`host` 网络模式) 部署模板, 覆盖单机与集群共 5 种常见场景. 单机与集群的 `v3.1-fixed` 固定基准见 [bench/README.md](./bench/README.md).

```text
databases/aikv/
├── single/      # 单机 (支持同机单开或双开)
├── cluster-6/   # 6 节点集群 (6379~6384 / Raft 16379~16384)
├── cluster-3/   # 3 节点集群 (A 套 6379~6381, B 套 6389~6391, 支持双开)
└── bench/       # 单机与集群共用的 v3.1-fixed 压测脚本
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

- **清盘**: 手动部署停止对应服务后直接清理宿主机数据目录 (例如 `rm -rf /var/lib/aiops/aikv-c6/*`). 若通过 `debug/bench.sh` 运行基准测试, 脚本会自动重建数据目录并独立预灌; 若直接在已有实例上手工调用 `v3.py`, 测量前会清理累积键 (`v3:list:*`, `v2:zadd:*`, `v2:hot:h`, `{v3h:*`) 并保留其余基线数据.
- **健康检查**:

  ```sh
  redis-cli -p 6379 PING
  redis-cli -p 6379 CLUSTER INFO
  ```

  集群应看到 `cluster_state:ok` 且 `cluster_slots_ok:16384`. 刚启动时可能短暂不是这个状态, 等它恢复后再压测.

## 5. `v3.1-fixed` 对齐构建, 同步与压测

标准对齐对照使用 `single` (`1 x 2C/2g`) 与 `cluster-6` (`6 x 2C/2g`), 统一通过仓库根目录 `debug/` 脚本驱动 (具体指标与 24 阶段明细见 [bench/README.md](./bench/README.md)):

```sh
./debug/build.sh                                        # 用本地 aidb 与 aikv 构建 aikv:dev
./debug/sync-aikv.sh                                    # 同步镜像与模板至 BENCH_HOST
./debug/bench.sh run aikv standalone                    # 运行单机 24 项基准
./debug/bench.sh run aikv cluster                       # 运行 6 节点集群 24 项基准
./debug/bench.sh baseline                               # 跑满 AiKv + Kvrocks 2.17.0 / 3.0.6 共 6 组固化基线
```

单机模板未改 `sync_wal`, 因此使用默认值 `false`. 集群节点的 `RaftLogDB` 仍按多数派强刷盘. 这两套默认语义不同, 对比结果时需要一起说明.
