#!/usr/bin/env python3
"""按 v3.1-fixed 规范压测已部署的单机或集群数据库. 仅使用标准库.

单机直连入口端口; 集群读取 CLUSTER SLOTS 为每个槽区间分配独立 HashTag,
总连接数与总 keyspace 与单机严格对齐; 热点阶段仅路由单槽保持单点热点语义.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from v3_record import (
    ResourceMonitor,
    collect_env,
    compare_runs as compare_recorded,
    detect_bench_error,
    parse_bench,
    parse_info,
)
from v3_seed import (
    ATOM_DOC,
    HEAVY_LUA,
    JSON_DOC,
    LUA_SCRIPT,
    RespClient,
    clean_all_accumulating,
    clean_stage_keys,
    prepare_prep,
    seed_base,
    seed_del,
    seed_hdel,
    seed_zrem,
    slice_count,
    split_counts,
)

VAL_1K = "x" * (1024 - 12) + "__rand_int__"
VAL_128 = "h" * (128 - 12) + "__rand_int__"
VAL_64 = "v" * (64 - 12) + "__rand_int__"
VAL_LPUSH = "l" * (64 - 12) + "__rand_int__"
ATOM_BATCH = (
    '[["JSON.NUMINCRBY","{v3atom}:doc1","$[*].Val","1"],'
    '["JSON.NUMINCRBY","{v3atom}:doc2","$[*].Val","1"]]'
)
HEAVY_ARG = '{"u":"__rand_int__","op":"w"}'

STAGES: list[dict[str, Any]] = [
    dict(key="evalsha_p1", label="EVALSHA light (P=1)", group="p0", weight=8.57, clients=128, requests=20000, pipeline=1, keyspace=10000, threads=4, mode="steady", warmup_seconds=5.0, args=("EVALSHA", "{lua_sha}", "1", "{v2l:__rand_int__}")),
    dict(key="evalsha_heavy_p1", label="EVALSHA heavy cjson+zset (P=1)", group="p0", weight=8.57, clients=128, requests=20000, pipeline=1, keyspace=10000, threads=4, mode="steady", warmup_seconds=5.0, args=("EVALSHA", "{heavy_lua_sha}", "2", "{v3h:__rand_int__}:h", "{v3h:__rand_int__}:z", HEAVY_ARG, "m__rand_int__")),
    dict(key="del_p1", label="DEL mixed (P=1)", group="p0", weight=11.00, clients=128, requests=100000, pipeline=1, keyspace=200000, threads=4, mode="destructive", seed_mode="del", warmup_args=("DEL", "v2:warm:del:__rand_int__"), warmup_keyspace=2000, args=("DEL", "v2:del:__rand_int__")),
    dict(key="get_1k_p1", label="GET 1KB (P=1)", group="p0", weight=6.41, clients=128, requests=30000, pipeline=1, keyspace=100000, threads=4, mode="steady", warmup_seconds=3.0, args=("GET", "v2:str:__rand_int__")),
    dict(key="hmget_p1", label="HMGET x10 (P=1)", group="p0", weight=5.21, clients=128, requests=30000, pipeline=1, keyspace=20000, threads=4, mode="steady", warmup_seconds=3.0, args=("HMGET", "v2:hm:__rand_int__", "f0", "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9")),
    dict(key="hdel_mk_p1", label="HDEL multi-key (P=1)", group="p0", weight=5.08, clients=128, requests=100000, pipeline=1, keyspace=200000, threads=4, mode="destructive", seed_mode="hdel", warmup_args=("HDEL", "v2:warm:hdel:__rand_int__", "f0"), warmup_keyspace=2000, args=("HDEL", "v2:hdel:__rand_int__", "f0")),
    dict(key="zrangebyscore_p1", label="ZRANGEBYSCORE 50 (P=1)", group="p0", weight=4.85, clients=128, requests=20000, pipeline=1, keyspace=1000, threads=4, mode="steady", warmup_seconds=3.0, args=("ZRANGEBYSCORE", "v2:z:__rand_int__", "100", "150", "WITHSCORES")),
    dict(key="set_1k_p1", label="SET 1KB (P=1)", group="p0", weight=4.69, clients=128, requests=25000, pipeline=1, keyspace=100000, threads=4, mode="steady", warmup_seconds=5.0, args=("SET", "v2:str:__rand_int__", VAL_1K)),
    dict(key="zrem_mk_p1", label="ZREM multi-key (P=1)", group="p0", weight=4.67, clients=128, requests=100000, pipeline=1, keyspace=1000, threads=4, mode="destructive", seed_mode="zrem", warmup_args=("ZREM", "v2:warm:zrem:__rand_int__", "m__rand_int__"), warmup_keyspace=20, args=("ZREM", "v2:zrem:__rand_int__", "m__rand_int__")),
    dict(key="hget_p1", label="HGET (P=1)", group="p0", weight=4.33, clients=128, requests=30000, pipeline=1, keyspace=20000, threads=4, mode="steady", warmup_seconds=3.0, args=("HGET", "v2:hm:__rand_int__", "f0")),
    dict(key="hset_mk_p1", label="HSET multi-key (P=1)", group="p0", weight=4.12, clients=128, requests=25000, pipeline=1, keyspace=20000, threads=4, mode="steady", warmup_seconds=5.0, args=("HSET", "v2:hset:__rand_int__", "f", VAL_128)),
    dict(key="zadd_mk_p1", label="ZADD multi-key (P=1)", group="p0", weight=3.92, clients=128, requests=20000, pipeline=1, keyspace=1000, threads=4, mode="steady", warmup_seconds=5.0, args=("ZADD", "v2:zadd:__rand_int__", "__rand_int__", "m__rand_int__")),
    dict(key="hgetall_p1", label="HGETALL 100 (P=1)", group="p0", weight=2.11, clients=128, requests=20000, pipeline=1, keyspace=2000, threads=4, mode="steady", warmup_seconds=3.0, args=("HGETALL", "v2:hall:__rand_int__")),
    dict(key="get_1k_p16", label="GET 1KB (P=16)", group="aux", weight=0.0, clients=64, requests=60000, pipeline=16, keyspace=100000, threads=4, mode="steady", warmup_seconds=3.0, args=("GET", "v2:str:__rand_int__")),
    dict(key="set_1k_p16", label="SET 1KB (P=16)", group="aux", weight=0.0, clients=64, requests=50000, pipeline=16, keyspace=100000, threads=4, mode="steady", warmup_seconds=5.0, args=("SET", "v2:str:__rand_int__", VAL_1K)),
    dict(key="blob15m_getrange_p1", label="[SP] 1.5MiB GETRANGE (P=1)", group="special", weight=0.0, clients=32, requests=2000, pipeline=1, keyspace=16, threads=4, mode="steady", warmup_seconds=2.0, round_seconds=5.0, min_requests=2000, pilot_requests=1000, args=("GETRANGE", "v2:blob:__rand_int__", "1572852", "1572863")),
    dict(key="blob15m_setrange_p1", label="[SP] 1.5MiB SETRANGE (P=1)", group="special", weight=0.0, clients=16, requests=400, pipeline=1, keyspace=16, threads=2, mode="steady", warmup_seconds=2.0, round_seconds=5.0, min_requests=400, pilot_requests=100, args=("SETRANGE", "v2:blob:__rand_int__", "4096", "__rand_int__")),
    dict(key="hset_hot_p16", label="[SP] HSET hot-key (P=16)", group="special", weight=0.0, clients=64, requests=40000, pipeline=16, keyspace=10000, threads=4, mode="steady", warmup_seconds=5.0, hotspot=True, args=("HSET", "v2:hot:h", "f:__rand_int__", VAL_64)),
    dict(key="json_set_p1", label="[P1] JSON.SET (P=1)", group="special", weight=0.0, clients=128, requests=25000, pipeline=1, keyspace=1000, threads=4, mode="steady", warmup_seconds=3.0, args=("JSON.SET", "v3:json:__rand_int__", "$", JSON_DOC)),
    dict(key="json_get_p1", label="[P1] JSON.GET proj (P=1)", group="special", weight=0.0, clients=128, requests=30000, pipeline=1, keyspace=1000, threads=4, mode="steady", warmup_seconds=3.0, args=("JSON.GET", "v3:json:__rand_int__", "$[*]['Version','Val']")),
    dict(key="setbit_p1", label="[P1] SETBIT 4K (P=1)", group="special", weight=0.0, clients=128, requests=25000, pipeline=1, keyspace=1000, threads=4, mode="steady", warmup_seconds=3.0, args=("SETBIT", "v3:bit:__rand_int__", "4095", "1")),
    dict(key="zscore_p1", label="[P1] ZSCORE (P=1)", group="special", weight=0.0, clients=128, requests=30000, pipeline=1, keyspace=1000, threads=4, mode="steady", warmup_seconds=3.0, args=("ZSCORE", "v2:z:__rand_int__", "m000000000500")),
    dict(key="lpush_p1", label="[P1] LPUSH (P=1)", group="special", weight=0.0, clients=128, requests=25000, pipeline=1, keyspace=1000, threads=4, mode="steady", warmup_seconds=3.0, args=("LPUSH", "v3:list:__rand_int__", VAL_LPUSH)),
    dict(key="atom_exec_p1", label="ATOM.EXEC JSON.NUMINCRBY x2 (P=1)", group="aikv-only", weight=0.0, clients=128, requests=25000, pipeline=1, keyspace=1, threads=4, mode="steady", warmup_seconds=5.0, prep=True, hotspot=True, args=("ATOM.EXEC", ATOM_BATCH)),
]

ACCUMULATING_KEYS = ("evalsha_heavy_p1", "zadd_mk_p1", "hset_hot_p16", "lpush_p1")


def crc16(data: bytes) -> int:
    crc = 0
    for ch in data:
        crc ^= ch << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if (crc & 0x8000) else (crc << 1) & 0xFFFF
    return crc


def crc16_slot(tag: str) -> int:
    return crc16(tag.encode("ascii")) % 16384


def _read_slots(cli: RespClient) -> list[tuple[int, int, int]]:
    head = cli.read_line()
    if head[:1] != b"*":
        raise RuntimeError(f"CLUSTER SLOTS failed: {head!r}")
    ranges = []
    for _ in range(int(head[1:])):
        item = cli.read_line()
        if item[:1] != b"*":
            raise RuntimeError(f"bad slot item {item!r}")
        count = int(item[1:])
        start = int(cli.read_reply())
        end = int(cli.read_reply())
        master = cli.read_line()
        mcount = int(master[1:])
        cli.read_reply()
        owner_port = int(cli.read_reply())
        for _ in range(mcount - 2):
            cli.read_reply()
        for _ in range(count - 3):
            rep = cli.read_line()
            for _ in range(int(rep[1:])):
                cli.read_reply()
        ranges.append((start, end, owner_port))
    return sorted(ranges, key=lambda x: (x[0], x[1]))


def cluster_slots(host: str, port: int) -> list[tuple[int, int, int]]:
    cli = RespClient(host, port)
    try:
        cli.queue(b"CLUSTER", b"SLOTS")
        cli.sock.sendall(b"".join(cli.out))
        cli.out.clear()
        cli.pending = 0
        return _read_slots(cli)
    finally:
        cli.close()


def owner_of(ranges: list[tuple[int, int, int]], slot: int) -> int:
    for start, end, port in ranges:
        if start <= slot <= end:
            return port
    raise RuntimeError(f"no owner for slot {slot}")


def slot_range_tags(host: str, port: int) -> list[tuple[int, str]]:
    """为 CLUSTER SLOTS 的每个槽区间分配 1 个专属 HashTag, 避免 Multi-Raft 组空转."""
    ranges = cluster_slots(host, port)
    assigned: list[tuple[int, str]] = []
    cursor = 0
    for start, end, owner in ranges:
        while cursor < 200_000:
            cand = f"s{cursor}"
            cursor += 1
            slot = crc16_slot(cand)
            if start <= slot <= end:
                assigned.append((owner, "{" + cand + "}"))
                break
        else:
            raise RuntimeError(f"failed to find hash tag for slot range [{start}, {end}]")
    return assigned


def rewrite(args: tuple[str, ...], tag: str, lua_sha: str, heavy_sha: str) -> list[str]:
    out = []
    for arg in args:
        val = arg.replace("{lua_sha}", lua_sha).replace("{heavy_lua_sha}", heavy_sha)
        if "{v3atom}" in val:
            val = val.replace("{v3atom}", f"{tag}:v3atom" if tag else "{v3atom}")
        elif "{v2l:" in val:
            val = val.replace("{v2l:__rand_int__}", f"{tag}:v2l:__rand_int__" if tag else "{v2l:__rand_int__}")
        elif "{v3h:" in val:
            val = val.replace("{v3h:__rand_int__}", f"{tag}:v3h:__rand_int__" if tag else "{v3h:__rand_int__}")
        elif tag and val.startswith(("v2:", "v3:")):
            val = f"{tag}:{val}"
        out.append(val)
    return out


def run_one(
    host: str,
    port: int,
    clients: int,
    requests: int,
    pipeline: int,
    threads: int,
    keyspace: int,
    args: list[str],
    load_cpuset: str = "",
) -> dict[str, float]:
    prefix = ["taskset", "-c", load_cpuset] if load_cpuset and shutil.which("taskset") else []
    eff_clients = max(clients, 1)
    eff_threads = min(max(threads, 1), eff_clients)
    cmd = [
        *prefix,
        "redis-benchmark", "-h", host, "-p", str(port),
        "-c", str(eff_clients), "-n", str(max(requests, 1)),
        "-P", str(pipeline), "--threads", str(eff_threads),
        "--precision", "2", "-r", str(max(keyspace, 1)),
        *args,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    output = (res.stdout or "") + (res.stderr or "")
    err = detect_bench_error(output)
    if err or res.returncode != 0:
        raise RuntimeError(err or output[-500:])
    parsed = parse_bench(output)
    parsed["requests"] = float(max(requests, 1))
    return parsed


def run_shards(
    host: str,
    jobs: list[tuple[int, int, int, int, int, list[str]]],
    pipeline: int,
    load_cpuset: str = "",
) -> dict[str, Any]:
    results: list[dict[str, float] | None] = [None] * len(jobs)
    errors: list[str] = []

    def one(idx: int, job: tuple[int, int, int, int, int, list[str]]) -> None:
        port, clients, requests, threads, keyspace, args = job
        try:
            results[idx] = run_one(host, port, clients, requests, pipeline, threads, keyspace, args, load_cpuset)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))

    workers = [threading.Thread(target=one, args=(i, job)) for i, job in enumerate(jobs)]
    for t in workers:
        t.start()
    for t in workers:
        t.join()
    if errors:
        raise RuntimeError(errors[0])
    parsed = [item for item in results if item is not None]
    total_req = sum(item["requests"] for item in parsed)
    duration = max(item["duration_s"] for item in parsed) or 0.001
    weight = total_req or 1.0
    return {
        "qps": total_req / duration,
        "sum_qps": sum(item["qps"] for item in parsed),
        "duration_s": duration,
        "requests": total_req,
        "p50_ms": sum(item["p50_ms"] * item["requests"] for item in parsed) / weight,
        "p95_ms": sum(item["p95_ms"] * item["requests"] for item in parsed) / weight,
        "p99_ms": max(item["p99_ms"] for item in parsed),
        "p999_ms": max(item["p999_ms"] for item in parsed),
        "max_ms": max(item["max_ms"] for item in parsed),
        "shard_qps": [item["qps"] for item in parsed],
    }


def _clean_active(host: str, active: list[tuple[int, str, str, str]], stage_key: str, ks_list: list[int]) -> dict[str, int]:
    found: dict[str, int] = {}
    deleted = 0
    for i, (port, tag, _s, _h) in enumerate(active):
        res = clean_stage_keys(host, port, tag, stage_key, ks_list[i])
        deleted += int(res["deleted"])
        for k, v in res["found"].items():  # type: ignore[union-attr]
            found[k] = found.get(k, 0) + int(v)
    return {"found": found, "deleted": deleted}


def _measure_window(
    host: str,
    jobs: list[tuple[int, int, int, int, int, list[str]]],
    pipeline: int,
    load_cpuset: str,
    monitor: ResourceMonitor | None,
) -> dict[str, Any]:
    started_at = time.time()
    snap = monitor.snapshot_start() if monitor else None
    t0 = time.monotonic()
    measured = run_shards(host, jobs, pipeline, load_cpuset)
    wall = time.monotonic() - t0
    ended_at = time.time()
    measured["started_at"] = started_at
    measured["ended_at"] = ended_at
    if monitor and snap is not None:
        measured["resources"] = monitor.snapshot_end(snap, wall)
    return measured


def measure(
    host: str,
    stage: dict[str, Any],
    slots: list[tuple[int, str, str, str]],
    load_cpuset: str,
    monitor: ResourceMonitor | None,
) -> dict[str, Any]:
    is_hotspot = bool(stage.get("hotspot")) and len(slots) > 1
    active = slots[:1] if is_hotspot else slots
    n = len(active)
    clients = split_counts(stage["clients"], n)
    threads = stage["threads"] if n == 1 else max(1, (stage["threads"] + n - 1) // n)
    ks_list = [stage["keyspace"]] if is_hotspot else [max(1, c) for c in split_counts(stage["keyspace"], n)]

    def jobs_for(requests: int, kss: list[int], arg_key: str) -> list[tuple[int, int, int, int, int, list[str]]]:
        reqs = split_counts(requests, n)
        return [
            (port, clients[i], reqs[i], threads, kss[i], rewrite(stage[arg_key], tag, sha, heavy))
            for i, (port, tag, sha, heavy) in enumerate(active)
        ]

    if stage["mode"] == "destructive":
        if stage.get("warmup_args"):
            w_kss = [max(1, c) for c in split_counts(stage["warmup_keyspace"], n)]
            run_shards(host, jobs_for(2000, w_kss, "warmup_args"), 1, load_cpuset)
        seed_fn = {"del": seed_del, "hdel": seed_hdel, "zrem": seed_zrem}[stage["seed_mode"]]
        with ThreadPoolExecutor(max_workers=min(4, n)) as pool:
            futs = [pool.submit(seed_fn, host, port, tag, i, n) for i, (port, tag, _s, _h) in enumerate(active)]
            for fut in futs:
                fut.result()
        measured = _measure_window(host, jobs_for(stage["requests"], ks_list, "args"), stage["pipeline"], load_cpuset, monitor)
        measured["measure_requests"] = stage["requests"]
        return measured

    pilot_n = stage.get("pilot_requests", 10_000)
    pilot = run_shards(host, jobs_for(pilot_n, ks_list, "args"), stage["pipeline"], load_cpuset)
    warm_reqs = max(pilot_n, int(pilot["qps"] * stage.get("warmup_seconds", 3.0)))
    warm = run_shards(host, jobs_for(warm_reqs, ks_list, "args"), stage["pipeline"], load_cpuset)
    if stage["key"] in ACCUMULATING_KEYS:
        _clean_active(host, active, stage["key"], ks_list)
    basis = warm["qps"] or pilot["qps"]
    reqs = max(stage.get("min_requests", 20_000), int(basis * stage.get("round_seconds", 10.0)))
    measured = _measure_window(host, jobs_for(reqs, ks_list, "args"), stage["pipeline"], load_cpuset, monitor)
    measured["measure_requests"] = reqs
    measured["pilot_qps"] = pilot["qps"]
    measured["warm_qps"] = warm["qps"]
    return measured


def selected_stages(names: str) -> list[dict[str, Any]]:
    if not names:
        return list(STAGES)
    wanted = [item.strip() for item in names.split(",") if item.strip()]
    known = {s["key"] for s in STAGES}
    missing = [name for name in wanted if name not in known]
    if missing:
        raise SystemExit(f"unknown stage: {', '.join(missing)}")
    return [s for s in STAGES if s["key"] in wanted]


def load_scripts(host: str, port: int) -> tuple[str, str]:
    cli = RespClient(host, port)
    try:
        sha = cli.call(b"SCRIPT", b"LOAD", LUA_SCRIPT.encode("utf-8"))
        heavy = cli.call(b"SCRIPT", b"LOAD", HEAVY_LUA.encode("utf-8"))
        return sha, heavy
    finally:
        cli.close()


def prepare_slots(args: argparse.Namespace) -> list[tuple[int, str, str, str]]:
    host, port = args.host, args.port
    if args.mode == "standalone":
        if args.skip_seed:
            sha, heavy = load_scripts(host, port)
        else:
            print("SEED base standalone", flush=True)
            t0 = time.monotonic()
            sha, heavy = seed_base(host, port, "", 0, 1, workers=16)
            print(f"SEED done {time.monotonic() - t0:.1f}s sha={sha}", flush=True)
        return [(port, "", sha, heavy)]

    tags = slot_range_tags(host, port)
    n_slots = len(tags)
    print(f"SLOT_RANGES count={n_slots} tags={tags}", flush=True)
    if args.skip_seed:
        shas = [load_scripts(host, owner) for owner, _tag in tags]
        return [(owner, tag, sha, heavy) for (owner, tag), (sha, heavy) in zip(tags, shas)]

    t0 = time.monotonic()
    results: list[tuple[int, str, str, str] | None] = [None] * n_slots

    def _seed_one(idx: int, owner: int, tag: str) -> None:
        print(f"SEED base cluster [{idx + 1}/{n_slots}] port={owner} tag={tag}", flush=True)
        sha, heavy = seed_base(host, owner, tag, idx, n_slots, workers=6)
        results[idx] = (owner, tag, sha, heavy)

    with ThreadPoolExecutor(max_workers=min(4, n_slots)) as pool:
        futs = [pool.submit(_seed_one, i, owner, tag) for i, (owner, tag) in enumerate(tags)]
        for fut in futs:
            fut.result()
    print(f"SEED done {time.monotonic() - t0:.1f}s", flush=True)
    return [r for r in results if r is not None]


def refresh_slots(host: str, port: int, slots_base: list[tuple[int, str, str, str]]) -> list[tuple[int, str, str, str]]:
    ranges = cluster_slots(host, port)
    refreshed = []
    owners = set()
    for _old, tag, sha, heavy in slots_base:
        owner = owner_of(ranges, crc16_slot(tag[1:-1]))
        owners.add(owner)
        refreshed.append((owner, tag, sha, heavy))
    for owner in sorted(owners):
        load_scripts(host, owner)
    return refreshed


def run_stage(
    host: str,
    stage: dict[str, Any],
    slots: list[tuple[int, str, str, str]],
    load_cpuset: str,
    monitor: ResourceMonitor | None,
) -> dict[str, Any]:
    if stage.get("prep"):
        target_slots = slots[:1] if (stage.get("hotspot") and len(slots) > 1) else slots
        for owner, tag, _sha, _heavy in target_slots:
            prepare_prep(host, owner, tag)
    item = measure(host, stage, slots, load_cpuset, monitor)
    item["supported"] = True
    item["label"] = stage["label"]
    item["group"] = stage["group"]
    item["weight"] = stage["weight"]
    print(
        f"  QPS={item['qps']:.1f} P50={item['p50_ms']:.3f} P99={item['p99_ms']:.3f} "
        f"P999={item['p999_ms']:.3f} n={item['measure_requests']}",
        flush=True,
    )
    return item


def run_mode(args: argparse.Namespace) -> int:
    stages = selected_stages(args.stages)
    slots_base = prepare_slots(args)
    time.sleep(1.5)
    keyspaces = {s["key"]: s["keyspace"] for s in STAGES if s["key"] in ACCUMULATING_KEYS}
    print("CLEAN accumulating keys (deterministic)", flush=True)
    data_state = clean_all_accumulating(args.host, slots_base, keyspaces)
    print(f"CLEAN found={data_state['found']} deleted={data_state['deleted']}", flush=True)

    info_cli = RespClient(args.host, args.port)
    try:
        info_text = info_cli.call(b"INFO")
    finally:
        info_cli.close()
    srv_info = parse_info(info_text)
    is_aikv = "aikv_version" in srv_info
    containers = [c.strip() for c in args.containers.split(",") if c.strip()]
    monitor = ResourceMonitor(containers, args.load_cpuset) if (containers or args.load_cpuset) else None
    env = collect_env(
        info_text,
        engine=args.engine,
        image=args.image,
        image_digest=args.image_digest,
        aikv_rev=args.aikv_rev,
        aidb_rev=args.aidb_rev,
        cpus=args.cpus,
        memory=args.memory,
        containers=containers,
        db_cpuset=args.db_cpuset,
        load_cpuset=args.load_cpuset,
        skip_seed=args.skip_seed,
        slot_ranges_count=len(slots_base),
    )

    results: dict[str, Any] = {}
    failed = False
    for stage in stages:
        print(f"STAGE {stage['key']} {stage['label']}", flush=True)
        if stage["group"] == "aikv-only" and not is_aikv:
            results[stage["key"]] = {
                "supported": False,
                "skipped": True,
                "reason": "aikv-only",
                "label": stage["label"],
                "group": stage["group"],
                "weight": stage["weight"],
            }
            print("  SKIP (aikv-only)", flush=True)
            continue
        slots = refresh_slots(args.host, args.port, slots_base) if args.mode == "cluster" else slots_base
        try:
            results[stage["key"]] = run_stage(args.host, stage, slots, args.load_cpuset, monitor)
        except Exception as exc:  # noqa: BLE001
            failed = True
            results[stage["key"]] = {
                "supported": False,
                "label": stage["label"],
                "group": stage["group"],
                "weight": stage["weight"],
                "error": str(exc)[:500],
            }
            print(f"  FAIL {str(exc)[:200]}", flush=True)

    payload = {
        "mode": args.mode,
        "host": args.host,
        "port": args.port,
        "stages": results,
        "recorded_at": time.time(),
        "env": env,
        "data_state": data_state,
        "cleanup_done": True,
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    print(f"WROTE {args.out}", flush=True)
    return 1 if failed else 0


def self_check() -> int:
    if crc16(b"123456789") != 0x31C3:
        raise SystemExit("CRC16 mismatch")
    if rewrite(("SET", "v2:str:__rand_int__", VAL_1K), "{s1}", "a" * 40, "b" * 40)[1] != "{s1}:v2:str:__rand_int__":
        raise SystemExit("cluster rewrite mismatch")
    plain = rewrite(("EVALSHA", "{lua_sha}", "1", "{v2l:__rand_int__}"), "", "c" * 40, "d" * 40)
    if plain[1] != "c" * 40 or plain[3] != "{v2l:__rand_int__}":
        raise SystemExit("standalone rewrite mismatch")
    if "{s3}:v3atom:doc1" not in rewrite(("ATOM.EXEC", ATOM_BATCH), "{s3}", "", "")[1]:
        raise SystemExit("atom rewrite mismatch")
    if len(STAGES) != 24:
        raise SystemExit(f"expected 24 stages, got {len(STAGES)}")
    zscore = next(s for s in STAGES if s["key"] == "zscore_p1")
    if zscore["args"][2] != "m000000000500":
        raise SystemExit(f"zscore member mismatch: {zscore['args']}")
    hotspots = {s["key"] for s in STAGES if s.get("hotspot")}
    if hotspots != {"hset_hot_p16", "atom_exec_p1"}:
        raise SystemExit(f"hotspot stages mismatch: {hotspots}")
    if sum(split_counts(100_000, 16)) != 100_000 or slice_count(1000, 15, 16) != 62:
        raise SystemExit("split_counts mismatch")
    sample = (
        "1000 requests completed in 0.10 seconds\n"
        "99.000% <= 1.20 milliseconds\n"
        "99.900% <= 3.45 milliseconds\n"
        "Summary:\n  throughput summary: 10000.00 requests per second\n"
        "  latency summary (msec):\n          avg       min       p50       p95       p99       max\n"
        "        0.50     0.10     0.40     0.90     1.20     5.00\n"
    )
    parsed = parse_bench(sample)
    if parsed["p999_ms"] != 3.45 or parsed["qps"] != 10000.0:
        raise SystemExit(f"parse_bench mismatch: {parsed}")
    print("SELF_CHECK_OK")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="v3.1-fixed standalone and cluster benchmark")
    sub = parser.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="run v3.1-fixed stages against a deployed instance")
    run.add_argument("mode", choices=("standalone", "cluster"))
    run.add_argument("--host", required=True)
    run.add_argument("--port", type=int, default=6379)
    run.add_argument("--out", required=True)
    run.add_argument("--stages", default="")
    run.add_argument("--skip-seed", action="store_true")
    run.add_argument("--engine", default="auto")
    run.add_argument("--image", default="")
    run.add_argument("--image-digest", default="")
    run.add_argument("--aikv-rev", default="")
    run.add_argument("--aidb-rev", default="")
    run.add_argument("--cpus", default="")
    run.add_argument("--memory", default="")
    run.add_argument("--containers", default="")
    run.add_argument("--db-cpuset", default="")
    run.add_argument("--load-cpuset", default="")

    cmp_parser = sub.add_parser("compare", help="compare 2..N benchmark JSON results")
    cmp_parser.add_argument("inputs", nargs="+")
    cmp_parser.add_argument("--out", default="")

    sub.add_parser("self-check", help="verify CRC, rewrite rules, stage definitions, and parser")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.cmd == "self-check":
        return self_check()
    if args.cmd == "compare":
        return compare_recorded(args, STAGES)
    return run_mode(args)


if __name__ == "__main__":
    raise SystemExit(main())
