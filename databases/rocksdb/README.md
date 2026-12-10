# RocksDB `db_bench` 对照模板

本目录提供 RocksDB 官方 `db_bench` Release 二进制的容器化构建与执行包装, 供 `AiDb` 黑盒性能编排器横向对照使用.

## 1. 构建镜像

```sh
docker build --build-arg ROCKSDB_VERSION="${ROCKSDB_VERSION:-v11.14.0}" -t aiops-rocksdb-bench:latest databases/rocksdb
```

## 2. 运行示例与 `AiDb` 对照

```sh
# 独立运行单次基准
bash databases/rocksdb/run-db-bench.sh --benchmarks=fillseq,readrandom,stats --db=/tmp/rocksdb-bench --num=100000

# 配合 AiDb Python 编排器横向对比
cd ../aidb
uv run --project .agents/tests/benchmark python .agents/tests/benchmark/cli.py run \
  --engine rocksdb \
  --engine-bin ../aiops/databases/rocksdb/run-db-bench.sh \
  --profile generic \
  --label rocksdb-ref
```
