# 单机与集群 v3.1 固定基准 (`v3.1-fixed`)

本目录用同一套 24 阶段业务加权压测测量已部署的单机或集群实例 (`AiKv`, `Kvrocks 2.17.0`, 定制 `Kvrocks 3.0.6`). 脚本在负载机上执行, 仅依赖 `python3` 与 `redis-benchmark`.

它只连接已经启动的实例. 它不构建镜像, 不启停容器, 也不清空 `/var/lib/aiops`.

```text
databases/aikv/bench/
├── v3.py         # 主控与 24 阶段调度 (含槽区间分流, 真单槽热点, warmup 后清理)
├── v3_seed.py    # RESP2 客户端, 确定性 keyspace 预灌与清理 (免全库 SCAN 冲刷 BlockCache)
├── v3_record.py  # 环境采集, P999 解析, cgroup v2 / proc 资源采样与多库对比报告
└── README.md
```

## 固定口径说明

- **单机**: 直连入口端口 (`6379`), 键名不带集群 `HashTag`.
- **集群槽区间分流**: 读取 `CLUSTER SLOTS` 返回的全部 `(start, end, owner_port)` 区间, 为每个槽区间分配 1 个 `HashTag` (例如 `AiKv` 6 节点覆盖全部 16 个 `DataGroup`, `Kvrocks` 3M3S 覆盖全部 3 个主节点槽段), 总连接数与总 keyspace 按 `split_counts` 严格守恒拆到各区间.
- **真单槽热点**: `hset_hot_p16` 与 `atom_exec_p1` 标注 `hotspot=True`, 集群模式下集中打向单个 `Slot`, 保持与单机一致的热点语义.
- **非 `AiKv` 引擎兼容**: `atom_exec_p1` (`group=aikv-only`) 在非 `AiKv` 引擎上自动标记 `SKIP` 且不置失败退出码.
- **确定性清理**: `evalsha_heavy_p1`, `zadd_mk_p1`, `hset_hot_p16`, `lpush_p1` 在运行前及 `warm` 结束后均按有界 keyspace 精确构造键名 `DEL` 清理, 避免全库 `SCAN` 冲刷 `BlockCache`, 也避免预热残余数据污染正式采样窗口.
- **P999 与资源采集**: 解析 `redis-benchmark --precision 2` 全量分位中的 `P999` 与 `Max`, 并通过本地 cgroup v2 与 `/proc/stat` 记录每阶段的 `db_cpu_pct_sum`, `load_cpu_pct` (`>= 85%` 触发饱和告警), `db_mem_peak_mb_sum`, `db_mem_anon_mb_sum` 及 `started_at`/`ended_at`.

## 运行

把本目录同步到负载机后执行, 目录里需同时包含 `v3.py`, `v3_seed.py` 和 `v3_record.py`:

```sh
python3 databases/aikv/bench/v3.py self-check

python3 databases/aikv/bench/v3.py run standalone \
  --host 127.0.0.1 --port 6379 --engine aikv \
  --image aikv:dev --image-digest <digest> --cpus 2 --memory 2g \
  --containers aikv-1 --db-cpuset 0-1 --load-cpuset 12-15 \
  --out /var/lib/aiops/bench-results/aikv-standalone.json

python3 databases/aikv/bench/v3.py run cluster \
  --host 127.0.0.1 --port 6379 --engine aikv \
  --image aikv:dev --image-digest <digest> --cpus 2 --memory 2g \
  --containers aikv-c6-1,aikv-c6-2,aikv-c6-3,aikv-c6-4,aikv-c6-5,aikv-c6-6 \
  --db-cpuset 0-11 --load-cpuset 12-15 \
  --out /var/lib/aiops/bench-results/aikv-cluster.json

python3 databases/aikv/bench/v3.py compare \
  /var/lib/aiops/bench-results/kvrocks-2.17.0-cluster.json \
  /var/lib/aiops/bench-results/kvrocks-3.0.6-cluster.json \
  /var/lib/aiops/bench-results/aikv-cluster.json \
  --out /var/lib/aiops/bench-results/compare-cluster.md
```

## 阶段清单 (24 阶段, P0 权重合计 73.53%)

| key | 场景 | 连接数 | pipeline | 类型 |
| :--- | :--- | ---: | ---: | :--- |
| `evalsha_p1` | EVALSHA light | 128 | 1 | 稳态写 |
| `evalsha_heavy_p1` | EVALSHA heavy | 128 | 1 | 稳态写 |
| `del_p1` | DEL mixed | 128 | 1 | 破坏性写 |
| `get_1k_p1` | GET 1KB | 128 | 1 | 稳态读 |
| `hmget_p1` | HMGET x10 | 128 | 1 | 稳态读 |
| `hdel_mk_p1` | HDEL multi-key | 128 | 1 | 破坏性写 |
| `zrangebyscore_p1` | ZRANGEBYSCORE 50 | 128 | 1 | 稳态读 |
| `set_1k_p1` | SET 1KB | 128 | 1 | 稳态写 |
| `zrem_mk_p1` | ZREM multi-key | 128 | 1 | 破坏性写 |
| `hget_p1` | HGET | 128 | 1 | 稳态读 |
| `hset_mk_p1` | HSET multi-key | 128 | 1 | 稳态写 |
| `zadd_mk_p1` | ZADD multi-key | 128 | 1 | 稳态写 |
| `hgetall_p1` | HGETALL 100 | 128 | 1 | 稳态读 |
| `get_1k_p16` | GET 1KB | 64 | 16 | 稳态读 |
| `set_1k_p16` | SET 1KB | 64 | 16 | 稳态写 |
| `blob15m_getrange_p1` | 1.5MiB GETRANGE | 32 | 1 | 稳态读 |
| `blob15m_setrange_p1` | 1.5MiB SETRANGE | 16 | 1 | 稳态写 |
| `hset_hot_p16` | HSET hot-key (单槽热点) | 64 | 16 | 稳态写 |
| `json_set_p1` | JSON.SET | 128 | 1 | 稳态写 |
| `json_get_p1` | JSON.GET 投影 | 128 | 1 | 稳态读 |
| `setbit_p1` | SETBIT 4K | 128 | 1 | 稳态写 |
| `zscore_p1` | ZSCORE (`m000000000500`) | 128 | 1 | 稳态读 |
| `lpush_p1` | LPUSH | 128 | 1 | 稳态写 |
| `atom_exec_p1` | ATOM.EXEC JSON.NUMINCRBY x2 (单槽热点, aikv-only) | 128 | 1 | 稳态写 |
