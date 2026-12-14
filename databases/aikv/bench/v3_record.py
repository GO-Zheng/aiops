"""记录 v3 压测环境, 并在测量前清理会累积的键."""

from __future__ import annotations

import json
import math
import platform
import shutil
import socket
import subprocess
import sys
from typing import Any


INFO_KEYS = (
    "aikv_version",
    "redis_version",
    "aidb_version",
    "aikv_git_sha1",
    "os",
    "arch_bits",
)


def benchmark_version() -> str:
    """读取本机 `redis-benchmark` 版本字符串."""
    binary = shutil.which("redis-benchmark") or "redis-benchmark"
    res = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10)
    text = (res.stdout or res.stderr or "").strip()
    if res.returncode != 0 or not text:
        raise RuntimeError(f"redis-benchmark --version failed: {text}")
    return text


def parse_info(text: str) -> dict[str, str]:
    """从 `INFO` 文本提取版本与系统字段."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line or line.startswith("#"):
            continue
        key, value = line.split(":", 1)
        if key in INFO_KEYS:
            out[key] = value.strip()
    return out


def collect_env(
    info_text: str,
    *,
    image: str,
    image_digest: str,
    cpus: str,
    memory: str,
    skip_seed: bool,
) -> dict[str, Any]:
    """汇总负载机工具版本, 服务端版本和调用方给出的镜像信息."""
    return {
        "redis_benchmark": benchmark_version(),
        "redis_benchmark_path": shutil.which("redis-benchmark") or "",
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "load_host": socket.gethostname(),
        "server": parse_info(info_text),
        "image": image,
        "image_digest": image_digest,
        "cpus": cpus,
        "memory": memory,
        "skip_seed": skip_seed,
    }


def scan_patterns(tag: str, stage_key: str | None = None) -> list[tuple[str, str]]:
    """返回当前分片上需要扫描的累积键模式."""
    prefix = f"{tag}:" if tag else ""
    heavy = f"{tag}:v3h:*" if tag else "{v3h:*"
    patterns = {
        "lpush_p1": [("v3:list", f"{prefix}v3:list:*")],
        "zadd_mk_p1": [("v2:zadd", f"{prefix}v2:zadd:*")],
        "evalsha_heavy_p1": [("v3h", heavy)],
        "hset_hot_p16": [],
    }
    if stage_key is None:
        return [item for group in patterns.values() for item in group]
    return list(patterns.get(stage_key, []))


def hot_key(tag: str) -> str:
    return f"{tag}:v2:hot:h" if tag else "v2:hot:h"


def scan_keys(cli: Any, pattern: str) -> list[str]:
    """按模式扫出当前节点上的键."""
    found: list[str] = []
    cursor = "0"
    for _ in range(100_000):
        reply = cli.call_value(b"SCAN", cursor.encode(), b"MATCH", pattern.encode(), b"COUNT", b"256")
        if not isinstance(reply, list) or len(reply) != 2:
            raise RuntimeError(f"unexpected SCAN reply for {pattern}: {reply!r}")
        cursor = str(reply[0])
        keys = reply[1] or []
        found.extend(str(key) for key in keys)
        if cursor == "0":
            return found
    raise RuntimeError(f"SCAN did not finish for {pattern}")


def delete_keys(cli: Any, keys: list[str]) -> int:
    """分批删除键, 返回实际删除数量."""
    deleted = 0
    for start in range(0, len(keys), 100):
        batch = keys[start : start + 100]
        deleted += int(cli.call(b"DEL", *[key.encode() for key in batch]) or 0)
    return deleted


def clean_shard(cli_factory: Any, host: str, port: int, tag: str, stage_key: str | None) -> dict[str, Any]:
    """检测并删除一个分片上会累积的键, 删除后再次确认已经不存在."""
    cli = cli_factory(host, port)
    try:
        found: dict[str, int] = {}
        deleted = 0
        for name, pattern in scan_patterns(tag, stage_key):
            keys = scan_keys(cli, pattern)
            found[name] = len(keys)
            deleted += delete_keys(cli, keys)
            left = scan_keys(cli, pattern)
            if left:
                raise RuntimeError(f"cleanup left {len(left)} keys for {pattern}")
        if stage_key in (None, "hset_hot_p16"):
            key = hot_key(tag)
            found["v2:hot:h"] = int(cli.call(b"HLEN", key.encode()) or 0)
            deleted += int(cli.call(b"DEL", key.encode()) or 0)
            if int(cli.call(b"EXISTS", key.encode()) or 0) != 0:
                raise RuntimeError(f"cleanup left hot key {key}")
        return {"found": found, "deleted": deleted, "port": port, "tag": tag}
    finally:
        cli.close()


def clean_accumulating(
    cli_factory: Any,
    host: str,
    shards: list[tuple[int, str, str, str]],
    stage_key: str | None = None,
) -> dict[str, Any]:
    """清理全部分片上的累积键, 并汇总发现数量."""
    found: dict[str, int] = {}
    deleted = 0
    shards_out = []
    for port, tag, _sha, _heavy in shards:
        one = clean_shard(cli_factory, host, port, tag, stage_key)
        shards_out.append(one)
        deleted += int(one["deleted"])
        for name, count in one["found"].items():
            found[name] = found.get(name, 0) + int(count)
    return {"found": found, "deleted": deleted, "shards": shards_out, "cleaned": True}


def env_mismatch(standalone: dict[str, Any], cluster: dict[str, Any]) -> str:
    """环境或起始状态不能对齐时返回原因, 否则返回空字符串."""
    left = standalone.get("env") or {}
    right = cluster.get("env") or {}
    if not left or not right:
        return "结果缺少环境记录, 不能确认测试工具一致."
    if left.get("redis_benchmark") != right.get("redis_benchmark"):
        return "redis-benchmark 版本不一致, 不能对比."
    if not standalone.get("cleanup_done") or not cluster.get("cleanup_done"):
        return "起始数据未完成累积键清理, 不能对比."
    return ""


def env_lines(standalone: dict[str, Any], cluster: dict[str, Any]) -> list[str]:
    """生成对比报告中的环境记录."""
    left = standalone.get("env") or {}
    right = cluster.get("env") or {}
    left_server = left.get("server") or {}
    right_server = right.get("server") or {}
    lines = [
        "## 测试环境",
        "",
        f"- 单机 `redis-benchmark`: `{left.get('redis_benchmark', '-')}`",
        f"- 集群 `redis-benchmark`: `{right.get('redis_benchmark', '-')}`",
        f"- 单机 Python: `{left.get('python', '-')}`",
        f"- 集群 Python: `{right.get('python', '-')}`",
        f"- 单机服务端: `{left_server.get('aikv_version', '-')}` / `{left_server.get('aidb_version', '-')}` / `{left_server.get('aikv_git_sha1', '-')}`",
        f"- 集群服务端: `{right_server.get('aikv_version', '-')}` / `{right_server.get('aidb_version', '-')}` / `{right_server.get('aikv_git_sha1', '-')}`",
        f"- 单机镜像: `{left.get('image', '-')}` `{left.get('image_digest', '-')}`",
        f"- 集群镜像: `{right.get('image', '-')}` `{right.get('image_digest', '-')}`",
        f"- 单机配额: `{left.get('cpus', '-')}` CPU, `{left.get('memory', '-')}`",
        f"- 集群配额: `{right.get('cpus', '-')}` CPU, `{right.get('memory', '-')}`",
        f"- 单机清理前发现: `{standalone.get('data_state', {}).get('found', '-')}`",
        f"- 集群清理前发现: `{cluster.get('data_state', {}).get('found', '-')}`",
        "",
    ]
    if left.get("image_digest") and right.get("image_digest") and left.get("image_digest") != right.get("image_digest"):
        lines.extend(["两侧镜像 digest 不同, 对比时需要一起看.", ""])
    if not left.get("image_digest") or not right.get("image_digest"):
        lines.extend(["镜像 digest 未记录. 运行时可用 `--image-digest` 写入.", ""])
    return lines


def weighted_ratio(stages: list[dict[str, Any]], standalone: dict[str, Any], cluster: dict[str, Any]) -> float | None:
    """P0 阶段全部成功时返回加权几何均值, 否则返回空."""
    num = 0.0
    den = 0.0
    for stage in stages:
        if stage["group"] != "p0" or stage["weight"] <= 0:
            continue
        left = standalone["stages"].get(stage["key"], {})
        right = cluster["stages"].get(stage["key"], {})
        if not left.get("supported") or not right.get("supported"):
            return None
        if left.get("qps", 0) <= 0 or right.get("qps", 0) <= 0:
            return None
        num += stage["weight"] * math.log(right["qps"] / left["qps"])
        den += stage["weight"]
    if den <= 0:
        return None
    return math.exp(num / den)


def compare_runs(args: Any, stages: list[dict[str, Any]]) -> int:
    """写出单机与集群对照表. 环境不一致或 P0 不完整时返回 1."""
    with open(args.standalone, encoding="utf-8") as fh:
        standalone = json.load(fh)
    with open(args.cluster, encoding="utf-8") as fh:
        cluster = json.load(fh)
    mismatch = env_mismatch(standalone, cluster)
    lines = [
        "# AiKv 单机与集群 v3 对比",
        "",
        "单机默认 `sync_wal=false`. 集群写入要等 `RaftLogDB` 多数派刷盘.",
        "集群 QPS 按总请求数除以最慢分片耗时计算. P50 按请求数加权, P99 取最差分片.",
        "",
        *env_lines(standalone, cluster),
        "| 场景 | 单机 QPS | 集群 QPS | 集群 / 单机 | 单机 P50 | 集群 P50 | 单机 P99 | 集群 P99 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for stage in stages:
        left = standalone["stages"].get(stage["key"])
        right = cluster["stages"].get(stage["key"])
        if not left or not right or not left.get("supported") or not right.get("supported"):
            lines.append(f"| {stage['label']} | - | - | - | - | - | - | - |")
            continue
        ratio = right["qps"] / left["qps"] if left["qps"] else 0.0
        lines.append(
            f"| {stage['label']} | {left['qps']:.0f} | {right['qps']:.0f} | {ratio:.2f} | "
            f"{left['p50_ms']:.2f} | {right['p50_ms']:.2f} | {left['p99_ms']:.2f} | {right['p99_ms']:.2f} |"
        )
    ratio = None if mismatch else weighted_ratio(stages, standalone, cluster)
    lines.append("")
    if mismatch:
        lines.append(mismatch)
        lines.append("P0 加权几何均值无法计算.")
    elif ratio is None:
        lines.append("P0 阶段不完整或有失败, 加权几何均值无法计算.")
    else:
        lines.append(f"P0 加权几何均值 (集群 / 单机): `{ratio:.3f}`.")
    text = "\n".join(lines) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"WROTE {args.out}", flush=True)
    else:
        sys.stdout.write(text)
    return 0 if ratio is not None else 1
