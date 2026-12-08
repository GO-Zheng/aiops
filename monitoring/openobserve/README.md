# OpenObserve 监控栈快速部署

本目录包含 OpenObserve 监控观测栈的两个 Compose 组件 (仅面向 Linux 部署环境):

- `compose.server.yaml`: OpenObserve 服务端 (默认映射 `5080` 端口, 数据落盘至 `${DATA_DIR:-/var/lib/aiops}/openobserve`).
- `compose.agent.yaml`: OTel HostMetrics 采集 Agent (采用 `host` 网络模式与 `pid: host`, 通过 `otel-collector.yaml` 采集宿主机指标并上报至 `OPENOBSERVE_ENDPOINT`).

## 快速部署步骤 (在目标节点执行)

以下命令均在仓库根目录 (如 `/opt/aiops`) 下执行:

1. **准备环境变量 `.env`**

   ```sh
   cp .env.example .env
   ```

   编辑 `.env`, 按需修改以下必填项:
   - `DATA_DIR`: 宿主机数据目录 (默认 `/var/lib/aiops`, 保持在仓库目录之外);
   - `ZO_ROOT_USER_EMAIL` / `ZO_ROOT_USER_PASSWORD`: OpenObserve 登录账号与密码 (密码中若含 `$` 需写成 `$$`);
   - `OPENOBSERVE_ENDPOINT`: 上报地址 (单机自采保持 `http://127.0.0.1:5080/api/default`, 多节点采向中心节点时改为服务端实际地址);
   - `OPENOBSERVE_AUTH_HEADER`: 执行以下命令生成并填入 `.env` (Linux 务必加 `base64 -w 0` 避免折行):

     ```sh
     printf 'Basic %s\n' "$(printf '%s:%s' "$ZO_ROOT_USER_EMAIL" "$ZO_ROOT_USER_PASSWORD" | base64 -w 0)"
     ```

   - `HOST_NAME`: 当前采集节点的唯一标识 (多节点采集时务必区分).

2. **创建宿主机数据目录**

   ```sh
   mkdir -p /var/lib/aiops/openobserve
   ```

3. **准备镜像 (离线或外网受限环境)**

   若目标节点可直接拉取公网镜像, 可跳过本步直接启动; 若无法直连外网镜像源, 先在可访问外网的开发机拉取并导入目标节点:

   ```sh
   docker pull public.ecr.aws/zinclabs/openobserve:v1.2.0
   docker pull otel/opentelemetry-collector-contrib:0.166.0

   docker save public.ecr.aws/zinclabs/openobserve:v1.2.0 | ssh <user>@<host> docker load
   docker save otel/opentelemetry-collector-contrib:0.166.0 | ssh <user>@<host> docker load
   ```

4. **启动 OpenObserve 服务端与采集 Agent**

   ```sh
   # 1. 启动 OpenObserve 服务端
   docker compose --env-file .env -f monitoring/openobserve/compose.server.yaml up -d

   # 2. 启动宿主机指标采集 Agent
   docker compose --env-file .env -f monitoring/openobserve/compose.agent.yaml up -d
   ```

5. **验证运行状态**

   ```sh
   docker ps
   curl -sf http://127.0.0.1:5080/healthz && echo "OPENOBSERVE_OK"
   docker logs --tail 50 aiops-hostmetrics
   ```

6. **停止服务**

   ```sh
   docker compose --env-file .env -f monitoring/openobserve/compose.agent.yaml down
   docker compose --env-file .env -f monitoring/openobserve/compose.server.yaml down
   ```

## 导入仪表盘 (`dashboards/`)

`dashboards/` 目录提供统一的多 Tab OpenObserve 仪表盘模板:

- `dashboards/aikv-overview.json` (**AiKv 监控总览**): 按排障动线内置 6 个 Tab 页签, 按 `host_name` 与 `container_name` 动态筛选 (Tab 5 宿主机资源按 `host_name` 筛选):
  - **总览与流量** (10 面板): 命令吞吐, 失败命令速率, 活跃连接, 连接建立/拒绝速率, 网络带宽, Keyspace/`EVALSHA` 命中率, 进程内存构成 (RSS/BlockCache/WriteBuffer/Lua), 实例 Uptime, `AiDb` 后台致命错误与进程 CPU 利用率 (user/sys);
  - **命令与慢日志** (9 面板): Top 15 命令 QPS, 基于 Histogram 的 15s 窗口 P50/P99/P999 延迟, 底层 `AiDb` `db_op` QPS 与 P99 延迟, 错误分类速率, SlowLog 缓冲条数与含 `instance` 归属的慢日志明细表;
  - **AiDb 存储引擎** (14 面板): 实时写放大 (总 WA & LSM WA), WAL/Flush/Compaction 带宽, Write Stall 速率/NoSlowdown 拒绝/P99 耗时/限流带宽, BlockCache 分层命中率与淘汰速率, TableCache/Bloom 有效率, MemTable/WriteBuffer 用量, Immutable MemTable 与活跃 Snapshot 数, 后台并发数与完成速率 (含 Tombstone/TrivialMove), CF SST/Pending/层级文件数;
  - **容器与 cgroup** (7 面板): 容器 CPU 利用率, CPU Throttling 限流周期与耗时, 容器内存用量 vs Limit, 内存占比, Page Cache 与块设备 I/O 速率;
  - **宿主机资源** (11 面板): 按 `host_name` 隔离的 CPU 利用率与分项拆解, 系统负载, 内存分布, 磁盘吞吐/IOPS/忙碌度, 文件系统用量, 网络吞吐, 网络包速率与丢包速率;
  - **集群与 Raft** (8 面板): `MetaRaft` Leader 状态, `Route Version`, `MultiRaft` Group 分布 (`total`/`leader`/`follower`), 集群重定向与跨槽拒绝, 迁移与待处理成员变更, `AppendBatcher` 速率与平均批大小, `RaftLogDB` 存储体积.

可在 OpenObserve Web UI (`Dashboards` -> `Import`) 手动导入, 或在服务端宿主机通过 API 一键导入:

```sh
set -a; . ./.env; set +a
for f in monitoring/openobserve/dashboards/*.json; do
  curl -sf -X POST \
    -H "Authorization: ${OPENOBSERVE_AUTH_HEADER}" \
    -H "Content-Type: application/json" \
    --data-binary "@${f}" \
    "http://127.0.0.1:${OPENOBSERVE_PORT:-5080}/api/default/dashboards"
done
```

## 多节点采集 (被测机 / 加压机仅启动 Agent)

在仅需采集指标、不运行 OpenObserve 服务端的节点上:
1. 只需准备 `otel/opentelemetry-collector-contrib:0.166.0` 镜像;
2. 在 `.env` 中将 `OPENOBSERVE_ENDPOINT` 指向监控中心机 (如 `http://<observer-ip>:5080/api/default`), 并设置唯一的 `HOST_NAME`;
3. 仅启动 `compose.agent.yaml`:

```sh
docker compose --env-file .env -f monitoring/openobserve/compose.agent.yaml up -d
```
