#!/usr/bin/env python3
"""按 v3 阶段压测已部署的 AiKv 单机或集群. 仅使用标准库.

单机直接打入口端口. 集群按当前槽位属主分流, 每个属主使用一个 hash tag,
总连接数与单机相同. 本脚本不启停容器, 也不清空数据目录.
测量前会检测并删除会随重复运行累积的键.
"""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from v3_record import clean_accumulating, collect_env, compare_runs as compare_recorded

VAL_1K = "x" * (1024 - 12) + "__rand_int__"
VAL_128 = "h" * (128 - 12) + "__rand_int__"
VAL_64 = "v" * (64 - 12) + "__rand_int__"
VAL_LPUSH = "l" * (64 - 12) + "__rand_int__"
JSON_DOC = '[{"Version":1,"Val":10,"Tag":"t"}]'
ATOM_DOC = '[{"Version":1,"Val":1}]'
ATOM_BATCH = (
    '[["JSON.NUMINCRBY","{v3atom}:doc1","$[*].Val","1"],'
    '["JSON.NUMINCRBY","{v3atom}:doc2","$[*].Val","1"]]'
)
HEAVY_ARG = '{"u":"__rand_int__","op":"w"}'
LUA_SCRIPT = (
    "local k = KEYS[1]\n"
    "local v = redis.call('HINCRBY', k, 'c', 1)\n"
    "redis.call('HSET', k, 'last', tostring(v))\n"
    "if v == 1 then redis.call('EXPIRE', k, 3600) end\n"
    "return v"
)
HEAVY_LUA = (
    "local k1, k2 = KEYS[1], KEYS[2]\n"
    "local obj = cjson.decode(ARGV[1])\n"
    "obj.cnt = (tonumber(redis.call('HGET', k1, 'c')) or 0) + 1\n"
    "redis.call('HSET', k1, 'c', tostring(obj.cnt), 'meta', cjson.encode(obj))\n"
    "redis.call('ZADD', k2, obj.cnt, ARGV[2])\n"
    "local top = redis.call('ZRANGEBYSCORE', k2, obj.cnt - 10, obj.cnt)\n"
    "if obj.cnt == 1 then redis.call('EXPIRE', k1, 3600); redis.call('EXPIRE', k2, 3600) end\n"
    "return #top"
)

STAGES = [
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
    dict(key="hset_hot_p16", label="[SP] HSET hot-key (P=16)", group="special", weight=0.0, clients=64, requests=40000, pipeline=16, keyspace=10000, threads=4, mode="steady", warmup_seconds=5.0, args=("HSET", "v2:hot:h", "f:__rand_int__", VAL_64)),
    dict(key="json_set_p1", label="[P1] JSON.SET (P=1)", group="special", weight=0.0, clients=128, requests=25000, pipeline=1, keyspace=1000, threads=4, mode="steady", warmup_seconds=3.0, args=("JSON.SET", "v3:json:__rand_int__", "$", JSON_DOC)),
    dict(key="json_get_p1", label="[P1] JSON.GET proj (P=1)", group="special", weight=0.0, clients=128, requests=30000, pipeline=1, keyspace=1000, threads=4, mode="steady", warmup_seconds=3.0, args=("JSON.GET", "v3:json:__rand_int__", "$[*]['Version','Val']")),
    dict(key="setbit_p1", label="[P1] SETBIT 4K (P=1)", group="special", weight=0.0, clients=128, requests=25000, pipeline=1, keyspace=1000, threads=4, mode="steady", warmup_seconds=3.0, args=("SETBIT", "v3:bit:__rand_int__", "4095", "1")),
    dict(key="zscore_p1", label="[P1] ZSCORE (P=1)", group="special", weight=0.0, clients=128, requests=30000, pipeline=1, keyspace=1000, threads=4, mode="steady", warmup_seconds=3.0, args=("ZSCORE", "v2:z:__rand_int__", "m000500")),
    dict(key="lpush_p1", label="[P1] LPUSH (P=1)", group="special", weight=0.0, clients=128, requests=25000, pipeline=1, keyspace=1000, threads=4, mode="steady", warmup_seconds=3.0, args=("LPUSH", "v3:list:__rand_int__", VAL_LPUSH)),
    dict(key="atom_exec_p1", label="ATOM.EXEC JSON.NUMINCRBY x2 (P=1)", group="aikv-only", weight=0.0, clients=128, requests=25000, pipeline=1, keyspace=1, threads=4, mode="steady", warmup_seconds=5.0, prep=True, args=("ATOM.EXEC", ATOM_BATCH)),
]


def crc16(data: bytes) -> int:
    crc = 0
    for ch in data:
        crc ^= ch << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def crc16_slot(tag: str) -> int:
    return crc16(tag.encode("ascii")) % 16384


class RespClient:
    def __init__(self, host: str, port: int, timeout: float = 30.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.buf = bytearray()
        self.pending = 0
        self.out: list[bytes] = []

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def queue(self, *args: bytes) -> None:
        self.out.append(f"*{len(args)}\r\n".encode("ascii"))
        for arg in args:
            self.out.append(f"${len(arg)}\r\n".encode("ascii"))
            self.out.append(arg)
            self.out.append(b"\r\n")
        self.pending += 1
        if self.pending >= 128:
            self.flush()

    def flush(self) -> list[str]:
        if not self.pending:
            return []
        payload = b"".join(self.out)
        count = self.pending
        self.out.clear()
        self.pending = 0
        self.sock.sendall(payload)
        return [self.read_reply() for _ in range(count)]

    def call(self, *args: bytes) -> str:
        self.flush()
        self.queue(*args)
        return self.flush()[0]

    def fill(self) -> None:
        chunk = self.sock.recv(65536)
        if not chunk:
            raise EOFError("connection closed")
        self.buf.extend(chunk)

    def read_line(self) -> bytes:
        while True:
            idx = self.buf.find(b"\r\n")
            if idx != -1:
                line = bytes(self.buf[:idx])
                del self.buf[: idx + 2]
                return line
            self.fill()

    def read_exact(self, size: int) -> bytes:
        while len(self.buf) < size:
            self.fill()
        data = bytes(self.buf[:size])
        del self.buf[:size]
        return data

    def read_value(self) -> object:
        head = self.read_line()
        if not head:
            raise RuntimeError("empty RESP reply")
        prefix, body = head[:1], head[1:]
        if prefix in (b"+", b":"):
            return body.decode("utf-8", errors="replace")
        if prefix == b"-":
            raise RuntimeError(body.decode("utf-8", errors="replace"))
        if prefix == b"$":
            n = int(body)
            if n < 0:
                return None
            return self.read_exact(n + 2)[:n].decode("utf-8", errors="replace")
        if prefix == b"*":
            n = int(body)
            if n < 0:
                return None
            return [self.read_value() for _ in range(n)]
        raise RuntimeError(f"unsupported RESP prefix {prefix!r}")

    def call_value(self, *args: bytes) -> object:
        self.flush()
        self.queue(*args)
        payload = b"".join(self.out)
        self.out.clear()
        self.pending = 0
        self.sock.sendall(payload)
        return self.read_value()

    def read_reply(self) -> str:
        head = self.read_line()
        if not head:
            raise RuntimeError("empty RESP reply")
        prefix, body = head[:1], head[1:]
        if prefix in (b"+", b":"):
            return body.decode("utf-8", errors="replace")
        if prefix == b"-":
            raise RuntimeError(body.decode("utf-8", errors="replace"))
        if prefix == b"$":
            n = int(body)
            if n < 0:
                return ""
            return self.read_exact(n + 2)[:n].decode("utf-8", errors="replace")
        if prefix == b"*":
            n = int(body)
            items = [self.read_reply() for _ in range(max(n, 0))]
            return json.dumps(items, ensure_ascii=False)
        raise RuntimeError(f"unsupported RESP prefix {prefix!r}")


def scaled(n: int, scale: float) -> int:
    return max(1, int(round(n * scale)))


def pfx(tag: str) -> str:
    return f"{tag}:" if tag else ""


def parallel_run(host: str, port: int, total: int, fn: Callable, workers: int = 16) -> None:
    if total <= 0:
        return
    used = min(workers, total)
    step = (total + used - 1) // used

    def worker(start: int, end: int) -> None:
        cli = RespClient(host, port)
        try:
            fn(cli, start, end)
            cli.flush()
        finally:
            cli.close()

    with ThreadPoolExecutor(max_workers=used) as pool:
        futs = [pool.submit(worker, s, min(s + step, total)) for s in range(0, total, step)]
        for fut in futs:
            fut.result()


def seed_strings(cli: RespClient, prefix: str, size: int, start: int, end: int) -> None:
    val = b"x" * size
    for s in range(start, end, 200):
        args: list[bytes] = [b"MSET"]
        for i in range(s, min(s + 200, end)):
            args.append(f"{prefix}:{i:012d}".encode("ascii"))
            args.append(val)
        cli.queue(*args)


def seed_hashes(cli: RespClient, prefix: str, fields: list[bytes], val: bytes, start: int, end: int) -> None:
    for i in range(start, end):
        args: list[bytes] = [b"HSET", f"{prefix}:{i:012d}".encode("ascii")]
        for name in fields:
            args.append(name)
            args.append(val)
        cli.queue(*args)


def seed_zsets(cli: RespClient, prefix: str, members: int, start: int, end: int) -> None:
    chunks: list[list[bytes]] = []
    for base in range(0, members, 200):
        pairs: list[bytes] = []
        for m in range(base, min(base + 200, members)):
            pairs.append(str(m).encode("ascii"))
            pairs.append(f"m{m:012d}".encode("ascii"))
        chunks.append(pairs)
    for i in range(start, end):
        key = f"{prefix}:{i:012d}".encode("ascii")
        for pairs in chunks:
            cli.queue(b"ZADD", key, *pairs)


def seed_base(host: str, port: int, tag: str, scale: float) -> tuple[str, str]:
    p = pfx(tag)
    parallel_run(host, port, scaled(100_000, scale), lambda c, s, e: seed_strings(c, f"{p}v2:str", 1024, s, e))
    hm_fields = [f"f{j}".encode("ascii") for j in range(10)]
    parallel_run(host, port, scaled(20_000, scale), lambda c, s, e: seed_hashes(c, f"{p}v2:hm", hm_fields, b"h" * 64, s, e))
    hall_fields = [f"f{j}".encode("ascii") for j in range(100)]
    parallel_run(host, port, scaled(2_000, scale), lambda c, s, e: seed_hashes(c, f"{p}v2:hall", hall_fields, b"y" * 64, s, e))
    parallel_run(host, port, scaled(1_000, scale), lambda c, s, e: seed_zsets(c, f"{p}v2:z", 1_000, s, e))
    parallel_run(host, port, scaled(2_000, scale), lambda c, s, e: seed_strings(c, f"{p}v2:warm:del", 256, s, e))
    parallel_run(host, port, scaled(2_000, scale), lambda c, s, e: seed_hashes(c, f"{p}v2:warm:hdel", [b"f0", b"f1"], b"w" * 64, s, e))
    parallel_run(host, port, scaled(20, scale), lambda c, s, e: seed_zsets(c, f"{p}v2:warm:zrem", 100, s, e), workers=4)

    def seed_json(cli: RespClient, start: int, end: int) -> None:
        doc = JSON_DOC.encode("ascii")
        for idx in range(start, end):
            cli.queue(b"JSON.SET", f"{p}v3:json:{idx:012d}".encode("ascii"), b"$", doc)

    parallel_run(host, port, scaled(1_000, scale), seed_json, workers=8)
    cli = RespClient(host, port)
    try:
        tail_off = str(1_572_864 - 12).encode("ascii")
        for i in range(scaled(16, scale)):
            cli.queue(b"SETRANGE", f"{p}v2:blob:{i:012d}".encode("ascii"), tail_off, b"123456789012")
        cli.flush()
        sha = cli.call(b"SCRIPT", b"LOAD", LUA_SCRIPT.encode("utf-8"))
        heavy = cli.call(b"SCRIPT", b"LOAD", HEAVY_LUA.encode("utf-8"))
        if len(sha) != 40 or len(heavy) != 40:
            raise RuntimeError(f"unexpected SCRIPT LOAD sha: {sha!r} {heavy!r}")
        sample = f"{p}v2:str:{0:012d}"
        strlen = cli.call(b"STRLEN", sample.encode("ascii"))
        if int(strlen) < 1024:
            raise RuntimeError(f"seed verify failed for {sample}: {strlen}")
    finally:
        cli.close()
    return sha, heavy


def seed_hdel(host: str, port: int, tag: str, scale: float) -> None:
    p = pfx(tag)
    parallel_run(host, port, scaled(200_000, scale), lambda c, s, e: seed_hashes(c, f"{p}v2:hdel", [b"f0", b"f1"], b"z" * 64, s, e))


def seed_del(host: str, port: int, tag: str, scale: float) -> None:
    p = pfx(tag)
    z_n = scaled(1_000, scale)
    s_n = scaled(199_000, scale)
    parallel_run(host, port, z_n, lambda c, s, e: seed_zsets(c, f"{p}v2:del", 80, s, e))

    def seed_del_strings(cli: RespClient, start: int, end: int) -> None:
        val = b"d" * 256
        for s in range(start, end, 200):
            args: list[bytes] = [b"MSET"]
            for i in range(s, min(s + 200, end)):
                args.append(f"{p}v2:del:{z_n + i:012d}".encode("ascii"))
                args.append(val)
            cli.queue(*args)

    parallel_run(host, port, s_n, seed_del_strings)


def seed_zrem(host: str, port: int, tag: str, scale: float) -> None:
    p = pfx(tag)
    parallel_run(host, port, scaled(1_000, scale), lambda c, s, e: seed_zsets(c, f"{p}v2:zrem", 1_000, s, e))


def read_slots(cli: RespClient) -> list[tuple[int, int, int]]:
    head = cli.read_line()
    if head[:1] != b"*":
        raise RuntimeError(f"CLUSTER SLOTS failed: {head!r}")
    n = int(head[1:])
    ranges = []
    for _ in range(n):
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
        for _extra in range(mcount - 2):
            cli.read_reply()
        for _rep in range(count - 3):
            rep = cli.read_line()
            rcount = int(rep[1:])
            for _f in range(rcount):
                cli.read_reply()
        ranges.append((start, end, owner_port))
    return ranges


def cluster_slots(host: str, port: int) -> list[tuple[int, int, int]]:
    cli = RespClient(host, port)
    try:
        cli.queue(b"CLUSTER", b"SLOTS")
        cli.sock.sendall(b"".join(cli.out))
        cli.out.clear()
        cli.pending = 0
        return read_slots(cli)
    finally:
        cli.close()


def owner_of(ranges: list[tuple[int, int, int]], slot: int) -> int:
    for start, end, port in ranges:
        if start <= slot <= end:
            return port
    raise RuntimeError(f"no owner for slot {slot}")


def master_tags(host: str, port: int) -> list[tuple[int, str]]:
    ranges = cluster_slots(host, port)
    ports = sorted({item[2] for item in ranges})
    assigned = []
    cursor = 0
    for owner in ports:
        while cursor < 100_000:
            cand = f"s{cursor}"
            cursor += 1
            slot = crc16_slot(cand)
            if owner_of(ranges, slot) == owner:
                assigned.append((owner, "{" + cand + "}"))
                break
        else:
            raise RuntimeError(f"failed to find hash tag for port {owner}")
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


def parse_bench(output: str) -> dict[str, float]:
    qps = duration = 0.0
    p50 = p95 = p99 = maximum = avg = 0.0
    for line in output.splitlines():
        if "requests completed in" in line:
            parts = line.split()
            duration = float(parts[4])
        elif line.strip().startswith("throughput summary:"):
            qps = float(line.split()[2])
    lines = output.splitlines()
    for i, line in enumerate(lines):
        if "latency summary" in line and i + 2 < len(lines):
            nums = lines[i + 2].split()
            if len(nums) >= 6:
                avg, p50, p95, p99, maximum = map(float, (nums[0], nums[2], nums[3], nums[4], nums[5]))
            break
    if qps <= 0:
        raise RuntimeError(output[-400:])
    return {
        "qps": qps,
        "duration_s": duration,
        "avg_ms": avg,
        "p50_ms": p50,
        "p95_ms": p95,
        "p99_ms": p99,
        "max_ms": maximum,
    }


def run_one(
    host: str,
    port: int,
    clients: int,
    requests: int,
    pipeline: int,
    threads: int,
    keyspace: int,
    args: list[str],
) -> dict[str, float]:
    cmd = [
        "redis-benchmark", "-h", host, "-p", str(port),
        "-c", str(max(clients, 1)), "-n", str(max(requests, 1)),
        "-P", str(pipeline), "--threads", str(max(threads, 1)),
        "--precision", "2", "-r", str(max(keyspace, 1)),
        *args,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    output = (res.stdout or "") + (res.stderr or "")
    upper = output.upper()
    for marker in ("MOVED", "ASK ", "CROSSSLOT", "NOSCRIPT", "WRONGTYPE", "CLUSTERDOWN", "ERR "):
        if marker in upper:
            raise RuntimeError(output[-500:])
    if res.returncode != 0:
        raise RuntimeError(output[-500:])
    parsed = parse_bench(output)
    parsed["requests"] = float(max(requests, 1))
    return parsed


def split_counts(total: int, n: int) -> list[int]:
    base, rem = divmod(total, n)
    return [base + (1 if i < rem else 0) for i in range(n)]


def run_shards(
    host: str,
    jobs: list[tuple[int, int, int, int, int, list[str]]],
    pipeline: int,
) -> dict[str, float]:
    results: list[dict[str, float] | None] = [None] * len(jobs)
    errors: list[str] = []

    def one(idx: int, job: tuple[int, int, int, int, int, list[str]]) -> None:
        port, clients, requests, threads, keyspace, args = job
        try:
            results[idx] = run_one(host, port, clients, requests, pipeline, threads, keyspace, args)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))

    workers = [threading.Thread(target=one, args=(i, job)) for i, job in enumerate(jobs)]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join()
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
        "max_ms": max(item["max_ms"] for item in parsed),
        "shard_qps": [item["qps"] for item in parsed],
    }


def prepare_prep(host: str, port: int, tag: str) -> None:
    cli = RespClient(host, port)
    try:
        doc1 = f"{tag}:v3atom:doc1" if tag else "{v3atom}:doc1"
        doc2 = f"{tag}:v3atom:doc2" if tag else "{v3atom}:doc2"
        cli.call(b"JSON.SET", doc1.encode(), b"$", ATOM_DOC.encode(), b"0")
        cli.call(b"JSON.SET", doc2.encode(), b"$", ATOM_DOC.encode(), b"0")
    finally:
        cli.close()


def measure(host: str, stage: dict, shards: list[tuple[int, str, str, str]]) -> dict:
    n = len(shards)
    clients = split_counts(stage["clients"], n)
    threads = stage["threads"] if n == 1 else max(1, (stage["threads"] + n - 1) // n)
    keyspace = stage["keyspace"] if n == 1 else max(1, stage["keyspace"] // n)

    def jobs_for(requests: int, ks: int, arg_key: str) -> list[tuple[int, int, int, int, int, list[str]]]:
        reqs = split_counts(requests, n)
        jobs = []
        for i, (port, tag, sha, heavy) in enumerate(shards):
            args = rewrite(stage[arg_key], tag, sha, heavy)
            jobs.append((port, clients[i], reqs[i], threads, ks, args))
        return jobs

    if stage["mode"] == "destructive":
        if stage.get("warmup_args"):
            warm_ks = stage["warmup_keyspace"] if n == 1 else max(1, stage["warmup_keyspace"] // n)
            run_shards(host, jobs_for(2000, warm_ks, "warmup_args"), 1)
        seed_mode = stage["seed_mode"]
        scale = 1.0 / n
        for port, tag, _sha, _heavy in shards:
            if seed_mode == "del":
                seed_del(host, port, tag, scale)
            elif seed_mode == "hdel":
                seed_hdel(host, port, tag, scale)
            else:
                seed_zrem(host, port, tag, scale)
        measured = run_shards(host, jobs_for(stage["requests"], keyspace, "args"), stage["pipeline"])
        measured["measure_requests"] = stage["requests"]
        return measured

    pilot_n = stage.get("pilot_requests", 10_000)
    pilot = run_shards(host, jobs_for(pilot_n, keyspace, "args"), stage["pipeline"])
    warm_reqs = max(pilot_n, int(pilot["qps"] * stage.get("warmup_seconds", 3.0)))
    warm = run_shards(host, jobs_for(warm_reqs, keyspace, "args"), stage["pipeline"])
    basis = warm["qps"] or pilot["qps"]
    reqs = max(stage.get("min_requests", 20_000), int(basis * stage.get("round_seconds", 10.0)))
    measured = run_shards(host, jobs_for(reqs, keyspace, "args"), stage["pipeline"])
    measured["measure_requests"] = reqs
    measured["pilot_qps"] = pilot["qps"]
    measured["warm_qps"] = warm["qps"]
    return measured


def selected_stages(names: str) -> list[dict]:
    if not names:
        return list(STAGES)
    wanted = [item.strip() for item in names.split(",") if item.strip()]
    known = {stage["key"] for stage in STAGES}
    missing = [name for name in wanted if name not in known]
    if missing:
        raise SystemExit(f"unknown stage: {', '.join(missing)}")
    return [stage for stage in STAGES if stage["key"] in wanted]


def load_scripts(host: str, port: int) -> tuple[str, str]:
    cli = RespClient(host, port)
    try:
        sha = cli.call(b"SCRIPT", b"LOAD", LUA_SCRIPT.encode("utf-8"))
        heavy = cli.call(b"SCRIPT", b"LOAD", HEAVY_LUA.encode("utf-8"))
        return sha, heavy
    finally:
        cli.close()


def prepare_shards(args: argparse.Namespace) -> list[tuple[int, str, str, str]]:
    host, port = args.host, args.port
    if args.mode == "standalone":
        if args.skip_seed:
            sha, heavy = load_scripts(host, port)
        else:
            print("SEED base standalone", flush=True)
            t0 = time.monotonic()
            sha, heavy = seed_base(host, port, "", 1.0)
            print(f"SEED done {time.monotonic() - t0:.1f}s sha={sha}", flush=True)
        return [(port, "", sha, heavy)]
    tags = master_tags(host, port)
    print(f"MASTERS {tags}", flush=True)
    shards = []
    scale = 1.0 / len(tags)
    t0 = time.monotonic()
    for owner, tag in tags:
        if args.skip_seed:
            sha, heavy = load_scripts(host, owner)
        else:
            print(f"SEED base cluster port={owner} tag={tag}", flush=True)
            sha, heavy = seed_base(host, owner, tag, scale)
        shards.append((owner, tag, sha, heavy))
    print(f"SEED done {time.monotonic() - t0:.1f}s", flush=True)
    return shards


def refresh_shards(
    host: str, port: int, shards_base: list[tuple[int, str, str, str]]
) -> list[tuple[int, str, str, str]]:
    ranges = cluster_slots(host, port)
    refreshed = []
    for _old, tag, sha, heavy in shards_base:
        inner = tag[1:-1]
        refreshed.append((owner_of(ranges, crc16_slot(inner)), tag, sha, heavy))
    for owner, _tag, _sha, _heavy in refreshed:
        load_scripts(host, owner)
    return refreshed


def run_stage(host: str, stage: dict, shards: list[tuple[int, str, str, str]]) -> dict:
    cleaned = None
    if stage["key"] in ("evalsha_heavy_p1", "zadd_mk_p1", "hset_hot_p16", "lpush_p1"):
        cleaned = clean_accumulating(RespClient, host, shards, stage["key"])
    if stage.get("prep"):
        for owner, tag, _sha, _heavy in shards:
            prepare_prep(host, owner, tag)
    item = measure(host, stage, shards)
    if cleaned is not None:
        item["cleanup"] = {"found": cleaned["found"], "deleted": cleaned["deleted"]}
    item["supported"] = True
    item["label"] = stage["label"]
    item["group"] = stage["group"]
    item["weight"] = stage["weight"]
    print(
        f"  QPS={item['qps']:.1f} P50={item['p50_ms']:.3f} P99={item['p99_ms']:.3f} n={item['measure_requests']}",
        flush=True,
    )
    return item


def run_mode(args: argparse.Namespace) -> int:
    stages = selected_stages(args.stages)
    shards_base = prepare_shards(args)
    time.sleep(1.5)
    print("CLEAN accumulating keys", flush=True)
    data_state = clean_accumulating(RespClient, args.host, shards_base)
    print(f"CLEAN found={data_state['found']} deleted={data_state['deleted']}", flush=True)
    info_cli = RespClient(args.host, args.port)
    try:
        info_text = info_cli.call(b"INFO")
    finally:
        info_cli.close()
    env = collect_env(
        info_text,
        image=args.image,
        image_digest=args.image_digest,
        cpus=args.cpus,
        memory=args.memory,
        skip_seed=args.skip_seed,
    )
    results = {}
    failed = False
    for stage in stages:
        print(f"STAGE {stage['key']} {stage['label']}", flush=True)
        shards = refresh_shards(args.host, args.port, shards_base) if args.mode == "cluster" else shards_base
        try:
            results[stage["key"]] = run_stage(args.host, stage, shards)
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
    write_result(args, results, env, data_state)
    return 1 if failed else 0


def write_result(args: argparse.Namespace, results: dict, env: dict, data_state: dict) -> None:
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


def compare_runs(args: argparse.Namespace) -> int:
    return compare_recorded(args, STAGES)


def self_check() -> int:
    if crc16(b"123456789") != 0x31C3:
        raise SystemExit("CRC16 mismatch")
    rewritten = rewrite(("SET", "v2:str:__rand_int__", VAL_1K), "{s1}", "a" * 40, "b" * 40)
    if rewritten[1] != "{s1}:v2:str:__rand_int__":
        raise SystemExit(f"cluster rewrite mismatch: {rewritten}")
    plain = rewrite(("EVALSHA", "{lua_sha}", "1", "{v2l:__rand_int__}"), "", "c" * 40, "d" * 40)
    if plain[1] != "c" * 40 or plain[3] != "{v2l:__rand_int__}":
        raise SystemExit(f"standalone rewrite mismatch: {plain}")
    atom = rewrite(("ATOM.EXEC", ATOM_BATCH), "{s3}", "", "")
    if "{s3}:v3atom:doc1" not in atom[1]:
        raise SystemExit(f"atom rewrite mismatch: {atom}")
    if len(STAGES) != 24:
        raise SystemExit(f"expected 24 stages, got {len(STAGES)}")
    print("SELF_CHECK_OK")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AiKv v3 standalone and cluster benchmark")
    sub = parser.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="run v3 stages against a deployed instance")
    run.add_argument("mode", choices=("standalone", "cluster"))
    run.add_argument("--host", required=True, help="deploy host reachable from the load host")
    run.add_argument("--port", type=int, default=6379)
    run.add_argument("--out", required=True)
    run.add_argument("--stages", default="", help="comma-separated stage keys, default all")
    run.add_argument("--skip-seed", action="store_true")
    run.add_argument("--image", default="", help="image name recorded in the result")
    run.add_argument("--image-digest", default="", help="image digest recorded in the result")
    run.add_argument("--cpus", default="", help="container CPU quota recorded in the result")
    run.add_argument("--memory", default="", help="container memory quota recorded in the result")

    cmp_parser = sub.add_parser("compare", help="compare standalone and cluster JSON results")
    cmp_parser.add_argument("standalone")
    cmp_parser.add_argument("cluster")
    cmp_parser.add_argument("--out", default="")

    sub.add_parser("self-check", help="check CRC, rewrite rules, and stage count")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.cmd == "self-check":
        return self_check()
    if args.cmd == "compare":
        return compare_runs(args)
    return run_mode(args)


if __name__ == "__main__":
    raise SystemExit(main())
