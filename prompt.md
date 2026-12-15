# AiKv 远端压测与监控执行卡

先读 [README.md](./README.md), [databases/aikv/README.md](./databases/aikv/README.md) 与 [databases/aikv/bench/README.md](./databases/aikv/bench/README.md). 所有环境地址与配额统一从本地 `.env` 读取 (`BENCH_HOST`, `MONITOR_HOST`, `SLOT_CPUS`, `SLOT_MEM`, `BENCH_SINGLE_CPUSET`, `BENCH_CLUSTER_CPUSETS`, `BENCH_LOAD_CPUSET`, `BENCH_RESULTS_DIR`).

## 执行前检查

- 核对 `../aidb` 与 `../aikv` Git 状态, 存在未提交改动时先向用户汇报, 未经确认不自行 commit.
- 保持 `BENCH_HOST` 宿主机 `aiops-hostmetrics` 与 `MONITOR_HOST` OpenObserve / Grafana 栈持续运行, 不修改监控指向配置.
- 容器保持 `host` 网络与 `aiops.metrics.enable=true`, 单机与集群均采用 `SLOT_CPUS` / `SLOT_MEM` (`2C / 2g`) 资源对齐.

## 标准流程 (`debug/` 单一入口)

1. 在 `aiops/` 下构建并同步 `aikv:dev` (自动写入 `aikv`/`aidb` rev label 并注入 `BENCH_HOST` 通告地址):

```sh
./debug/build.sh
./debug/sync-aikv.sh
```

2. 运行 `v3.1-fixed` 对齐压测 (结果落盘于 `BENCH_HOST:${BENCH_RESULTS_DIR}`):

```sh
# 单机 / 6 节点集群快速回归 (按需加 --stages csv 与 --keep-up)
./debug/bench.sh run aikv standalone --out-dir "${BENCH_RESULTS_DIR}/dev"
./debug/bench.sh run aikv cluster --out-dir "${BENCH_RESULTS_DIR}/dev"

# 全量 6 组多库固化基线 (AiKv, Kvrocks 2.17.0, Kvrocks 3.0.6 单机与集群)
./debug/bench.sh baseline
```

## 完成标准与汇报项

- 汇报 `aidb` / `aikv` 提交哈希, `aikv:dev` 镜像 digest, `redis-benchmark` 版本与负载机信息.
- 汇报 `24` 阶段完成情况, 关键指标 QPS / P50 / P99 / P999, P0 与全量几何平均倍数.
- 核验容器峰值内存 `< 1.85 GiB` 且 `OOMKilled=false` / `RestartCount=0`, 并确认 `MONITOR_HOST` OpenObserve 已入库本次指标.
- 说明语义差异: 单机默认 `sync_wal=false`, 集群写入经 `RaftLogDB` 多数派强刷落盘.
- 保持结果文件路径明确, 仅在用户确认后才执行 `git commit`, 禁止自动 `git push`.
