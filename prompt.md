在 192.168.1.116 上重新部署并跑 AiKv v3 对照测试. 以后这套测试只在这台机器上做.

先读 aiops/README.md, aiops/databases/aikv/README.md 和 aiops/databases/aikv/bench/README.md. 不要用 lab/ 里的旧压测流程.

目标:
- 部署机和负载机都是 192.168.1.116, SSH 用户 root.
- 监控中心是 192.168.1.112. 116 上的 AiKv 必须继续接入 112 的 OpenObserve / Grafana.
- 保留 116 上的 aiops-hostmetrics, 不要停它, 也不要改它指向 112 的配置.
- 容器继续使用 host 网络, metrics 标签 aiops.metrics.enable=true. 单机 metrics 端口 9190, 集群 A 套为 9190 / 9191 / 9192.

镜像:
- 用当前工作区的 aidb 和 aikv 源码, 在本机 aiops/ 下执行 ./debug/build.sh, 构建 linux/amd64 的 aikv:dev.
- 不要在 116 上重新构建镜像.
- 用 docker save aikv:dev | ssh root@192.168.1.116 docker load 传过去.
- 记录 116 上 docker image inspect aikv:dev 得到的镜像 ID, 压测时用 --image-digest 写入结果.
- 如果 aidb 或 aikv 有未提交修改, 先检查并告诉我. 不要自行 commit.

部署前清理:
- 先停掉 116 上正在跑的 v3.py 和 redis-benchmark.
- 删除 116 上现有 AiKv 容器, 包括单机, cluster-3 A/B 和 cluster-6.
- 清空 /var/lib/aiops 下的 aikv 数据目录, 包括 aikv, aikv-* .
- 不要删除监控相关目录, 不要动 112.

部署:
- 用 rsync -az 把 aiops/databases/aikv/ 同步到 116 的 /opt/aiops/databases/aikv/, 排除 __pycache__.
- 只改 116 上的集群 toml 副本, 把 127.0.0.1 换成 192.168.1.116. 不要把真实地址写回仓库.
- 每个容器保持默认 2 CPU 和 2g 内存.
- 先启动单机:
  cd /opt/aiops
  docker compose -p aikv-1 -f databases/aikv/single/compose.yaml up -d
- 确认 redis-cli -p 6379 PING 成功, 并且 127.0.0.1:9190/metrics 有数据.
- 到 112 确认 OpenObserve 已收到 host_name=aikv-116, container_name=aikv-1 的指标.
- 单机测完后停掉单机, 再只启动一套 3 节点集群:
  docker compose -f databases/aikv/cluster-3/compose.a.yaml up -d
- 等到 cluster_state:ok 且 cluster_slots_ok:16384. 再等 leader 分布稳定后开始压测.
- 确认 112 已收到 aikv-c3a-1, aikv-c3a-2, aikv-c3a-3 的指标.
- 不要同时启动单机和集群, 它们都占用 6379.
- 不要启动 cluster-3 B 套或 cluster-6.

压测:
- 在 116 上执行, 目录必须同时有 v3.py 和 v3_record.py.
- 先运行 python3 v3.py self-check.
- --host 使用 127.0.0.1, --port 6379.
- 结果写到 /var/lib/aiops/bench-results/.
- 单机:
  python3 v3.py run standalone --host 127.0.0.1 --port 6379 --image aikv:dev --image-digest <116上的镜像ID> --cpus 2 --memory 2g --out /var/lib/aiops/bench-results/standalone.json
- 集群:
  python3 v3.py run cluster --host 127.0.0.1 --port 6379 --image aikv:dev --image-digest <116上的镜像ID> --cpus 2 --memory 2g --out /var/lib/aiops/bench-results/cluster.json
- 对比:
  python3 v3.py compare /var/lib/aiops/bench-results/standalone.json /var/lib/aiops/bench-results/cluster.json --out /var/lib/aiops/bench-results/compare.md
- 测量前脚本会清理会累积的键. 不要跳过预灌, 除非我另外说明.

完成后告诉我:
- 使用的 aidb / aikv 提交, 以及是否有未提交修改.
- 镜像 ID, redis-benchmark 版本, 负载机.
- 24 个阶段是否全部成功.
- 单机与集群的 QPS, P50, P99, 以及 P0 加权几何均值.
- 112 是否收到这次测试的监控数据.
- 结果文件路径.
- 单机默认 sync_wal=false, 集群写入要等 RaftLogDB 多数派刷盘, 对比时一起说明.

测试结束后把 cluster-3 A 套留在运行状态, 并保持监控接入 112.
不要 git push. 不要改 business/ 和 reference/.
