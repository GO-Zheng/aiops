# AiKv 单机与集群 v3 压测

本目录用同一套 v3 阶段测量已部署的 AiKv. 阶段, 连接数, pipeline, keyspace, 载荷和预热方式与单机 v3 黑盒压测一致. 脚本在负载机上执行, 依赖 `python3` 与 `redis-benchmark`.

它只连接已经启动的实例. 它不构建镜像, 不启停容器, 也不清空 `/var/lib/aiops`.

测量开始前会扫描会累积的键, 发现后删除, 再确认这些键已经不存在. 范围是 `v3:list:*`, `v2:zadd:*`, `v2:hot:h`, 以及 EVALSHA heavy 使用的 `{v3h:*` 键. 集群按各分片的 hash tag 清理对应键. 这样 `LPUSH`, `ZADD`, 热键 `HSET` 和 heavy `EVALSHA` 每次都从空结构开始.

## 测什么

- 单机: 打一个入口端口. 键名不带集群 hash tag.
- 集群: 使用同一套阶段. 仅加 `redis-benchmark --cluster` 不够, 因为自定义命令需要稳定的 `{tag}`, 而且按请求挑选 tag 时, 短写不会填上随后要读的键.
- 集群模式会读取 `CLUSTER SLOTS`, 给每个当前槽位属主分配一个 hash tag, 并把单机的总连接数拆到这些属主上. 每个分片连到该 tag 当前所属端口.
- 集群预灌按属主数量缩放为 `1/N`, 总数据量与单机对齐.
- 集群 QPS 等于总请求数除以最慢分片的耗时. P50 按请求数加权, P99 取最差分片.

稳态阶段先跑一轮 pilot, 再按测得的 QPS 预热, 然后按预热 QPS 决定正式请求数, 目标大约 10 秒. 破坏性阶段先预热, 再重新灌数, 然后按固定请求数测量.

## 运行

把本目录拷到负载机后执行, 目录里需要同时有 `v3.py` 和 `v3_record.py`. `--host` 填部署机上负载机可以访问的地址. 单机和集群如果都使用 `6379`, 需要分开部署后再分别测量.

```sh
python3 databases/aikv/bench/v3.py self-check

python3 databases/aikv/bench/v3.py run standalone \
  --host <部署机地址> --port 6379 \
  --image aikv:dev --image-digest <镜像digest> --cpus 2 --memory 2g \
  --out /tmp/aikv-v3-standalone.json

python3 databases/aikv/bench/v3.py run cluster \
  --host <部署机地址> --port 6379 \
  --image aikv:dev --image-digest <镜像digest> --cpus 2 --memory 2g \
  --out /tmp/aikv-v3-cluster.json

python3 databases/aikv/bench/v3.py compare \
  /tmp/aikv-v3-standalone.json /tmp/aikv-v3-cluster.json \
  --out /tmp/aikv-v3-compare.md
```

只跑部分阶段时加上 `--stages set_1k_p1,get_1k_p1`. 数据已经按同一套键灌好时, 可以加 `--skip-seed`. 跳过预灌后, 读阶段要求对应键已经存在.

任一阶段失败会写入 JSON 的 `error` 字段, 其余阶段继续. 有失败时进程退出码为 `1`.

## 结果怎么读

单机默认 `storage.sync_wal=false`, 写入返回时数据可以还在页缓存里. 集群写入要等 `RaftLogDB` 在多数派上刷盘. 两边的默认持久化语义不同, 对比时要一起看.

同一镜像, 同一配额, 同一套阶段下, 集群读通常可以高于单机, 因为请求分到多个属主. 集群写会低于单机默认配置, 主要成本在多数派日志刷盘, 以及 pipeline 和热键上的排队.

P0 加权几何均值只统计 `group=p0` 且权重大于 0 的阶段, 计算集群 QPS 相对单机 QPS 的加权几何平均. 任一这类阶段缺失, 失败, 或 QPS 不大于 0 时, 不计算该均值, `compare` 退出码为 `1`.

结果 JSON 记录 `redis-benchmark` 版本, Python 版本, 负载机, 服务端 `aikv_version` / `aidb_version` / `aikv_git_sha1`, 以及调用方传入的镜像, digest, CPU 和内存. 同时记录清理前发现的累积键数量. 两侧 `redis-benchmark` 版本不同, 或缺少环境记录, 或没有完成清理时, `compare` 不计算几何均值并返回 `1`.

## 阶段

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
| `hset_hot_p16` | HSET hot-key | 64 | 16 | 稳态写 |
| `json_set_p1` | JSON.SET | 128 | 1 | 稳态写 |
| `json_get_p1` | JSON.GET 投影 | 128 | 1 | 稳态读 |
| `setbit_p1` | SETBIT 4K | 128 | 1 | 稳态写 |
| `zscore_p1` | ZSCORE | 128 | 1 | 稳态读 |
| `lpush_p1` | LPUSH | 128 | 1 | 稳态写 |
| `atom_exec_p1` | ATOM.EXEC JSON.NUMINCRBY x2 | 128 | 1 | 稳态写 |

部署步骤见 [../README.md](../README.md).
