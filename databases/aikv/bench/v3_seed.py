"""v3.1-fixed 压测预灌, 确定性清理与 RESP2 客户端模块. 仅使用标准库."""

from __future__ import annotations

import json
import socket
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

JSON_DOC = '[{"Version":1,"Val":10,"Tag":"t"}]'
ATOM_DOC = '[{"Version":1,"Val":1}]'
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


class RespClient:
    """轻量同步 RESP2 客户端."""

    def __init__(self, host: str, port: int, timeout: float = 30.0) -> None:
        self.host = host
        self.port = port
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

    def _fill(self) -> None:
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
            self._fill()

    def _read_exact(self, size: int) -> bytes:
        while len(self.buf) < size:
            self._fill()
        data = bytes(self.buf[:size])
        del self.buf[:size]
        return data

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
            return self._read_exact(n + 2)[:n].decode("utf-8", errors="replace")
        if prefix == b"*":
            n = int(body)
            items = [self.read_reply() for _ in range(max(n, 0))]
            return json.dumps(items, ensure_ascii=False)
        raise RuntimeError(f"unsupported RESP prefix {prefix!r}")


def split_counts(total: int, n: int) -> list[int]:
    """将总量确定性切分为 n 份, 保证求和严格等于 total."""
    base, rem = divmod(total, n)
    return [base + (1 if i < rem else 0) for i in range(n)]


def slice_count(total: int, idx: int, n: int) -> int:
    """返回第 idx 个区间的确定性键数量."""
    return split_counts(total, n)[idx]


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


def _verify_base(cli: RespClient, p: str) -> None:
    checks = [
        (b"STRLEN", f"{p}v2:str:{0:012d}", 1024),
        (b"HLEN", f"{p}v2:hm:{0:012d}", 10),
        (b"HLEN", f"{p}v2:hall:{0:012d}", 100),
        (b"ZCARD", f"{p}v2:z:{0:012d}", 1000),
        (b"STRLEN", f"{p}v2:blob:{0:012d}", 1_572_864),
    ]
    for cmd, key, minimum in checks:
        val = int(cli.call(cmd, key.encode("ascii")) or 0)
        if val < minimum:
            raise RuntimeError(f"seed verify failed for {cmd.decode()} {key}: {val} < {minimum}")
    zscore = cli.call(b"ZSCORE", f"{p}v2:z:{0:012d}".encode("ascii"), b"m000000000500")
    if zscore != "500":
        raise RuntimeError(f"seed verify failed for ZSCORE m000000000500: {zscore!r}")


def seed_base(host: str, port: int, tag: str, idx: int, n_slots: int, workers: int = 8) -> tuple[str, str]:
    """预灌基础数据集并加载 Lua 脚本, 键数量与压测 keyspace 严格对齐."""
    p = pfx(tag)
    parallel_run(host, port, slice_count(100_000, idx, n_slots), lambda c, s, e: seed_strings(c, f"{p}v2:str", 1024, s, e), workers=workers)
    hm_fields = [f"f{j}".encode("ascii") for j in range(10)]
    parallel_run(host, port, slice_count(20_000, idx, n_slots), lambda c, s, e: seed_hashes(c, f"{p}v2:hm", hm_fields, b"h" * 64, s, e), workers=workers)
    hall_fields = [f"f{j}".encode("ascii") for j in range(100)]
    parallel_run(host, port, slice_count(2_000, idx, n_slots), lambda c, s, e: seed_hashes(c, f"{p}v2:hall", hall_fields, b"y" * 64, s, e), workers=workers)
    parallel_run(host, port, slice_count(1_000, idx, n_slots), lambda c, s, e: seed_zsets(c, f"{p}v2:z", 1_000, s, e), workers=workers)
    parallel_run(host, port, slice_count(2_000, idx, n_slots), lambda c, s, e: seed_strings(c, f"{p}v2:warm:del", 256, s, e), workers=workers)
    parallel_run(host, port, slice_count(2_000, idx, n_slots), lambda c, s, e: seed_hashes(c, f"{p}v2:warm:hdel", [b"f0", b"f1"], b"w" * 64, s, e), workers=workers)
    parallel_run(host, port, slice_count(20, idx, n_slots), lambda c, s, e: seed_zsets(c, f"{p}v2:warm:zrem", 100, s, e), workers=min(4, workers))

    def seed_json(cli: RespClient, start: int, end: int) -> None:
        doc = JSON_DOC.encode("ascii")
        for item in range(start, end):
            cli.queue(b"JSON.SET", f"{p}v3:json:{item:012d}".encode("ascii"), b"$", doc)

    try:
        parallel_run(host, port, slice_count(1_000, idx, n_slots), seed_json, workers=min(8, workers))
    except RuntimeError:
        pass  # 不支持 JSON.SET 的引擎跳过 JSON 预灌

    cli = RespClient(host, port)
    try:
        tail_off = str(1_572_864 - 12).encode("ascii")
        for i in range(slice_count(16, idx, n_slots)):
            cli.queue(b"SETRANGE", f"{p}v2:blob:{i:012d}".encode("ascii"), tail_off, b"123456789012")
        cli.flush()
        sha = cli.call(b"SCRIPT", b"LOAD", LUA_SCRIPT.encode("utf-8"))
        heavy = cli.call(b"SCRIPT", b"LOAD", HEAVY_LUA.encode("utf-8"))
        if len(sha) != 40 or len(heavy) != 40:
            raise RuntimeError(f"unexpected SCRIPT LOAD sha: {sha!r} {heavy!r}")
        _verify_base(cli, p)
    finally:
        cli.close()
    return sha, heavy


def seed_hdel(host: str, port: int, tag: str, idx: int, n_slots: int) -> None:
    p = pfx(tag)
    total = slice_count(200_000, idx, n_slots)
    parallel_run(host, port, total, lambda c, s, e: seed_hashes(c, f"{p}v2:hdel", [b"f0", b"f1"], b"z" * 64, s, e))


def seed_del(host: str, port: int, tag: str, idx: int, n_slots: int) -> None:
    p = pfx(tag)
    z_n = slice_count(1_000, idx, n_slots)
    s_n = slice_count(199_000, idx, n_slots)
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


def seed_zrem(host: str, port: int, tag: str, idx: int, n_slots: int) -> None:
    p = pfx(tag)
    total = slice_count(1_000, idx, n_slots)
    parallel_run(host, port, total, lambda c, s, e: seed_zsets(c, f"{p}v2:zrem", 1_000, s, e))


def prepare_prep(host: str, port: int, tag: str) -> None:
    cli = RespClient(host, port)
    try:
        doc1 = f"{tag}:v3atom:doc1" if tag else "{v3atom}:doc1"
        doc2 = f"{tag}:v3atom:doc2" if tag else "{v3atom}:doc2"
        cli.call(b"JSON.SET", doc1.encode(), b"$", ATOM_DOC.encode(), b"0")
        cli.call(b"JSON.SET", doc2.encode(), b"$", ATOM_DOC.encode(), b"0")
    finally:
        cli.close()


def _delete_key_list(cli: RespClient, keys: list[bytes]) -> int:
    deleted = 0
    for start in range(0, len(keys), 200):
        batch = keys[start : start + 200]
        deleted += int(cli.call(b"DEL", *batch) or 0)
    if keys:
        for sample in (keys[0], keys[len(keys) // 2], keys[-1]):
            if int(cli.call(b"EXISTS", sample) or 0) != 0:
                raise RuntimeError(f"cleanup left key {sample!r}")
    return deleted


def _keys_for_stage(tag: str, stage_key: str, ks: int) -> list[tuple[str, list[bytes]]]:
    p = pfx(tag)
    if stage_key == "lpush_p1":
        return [("v3:list", [f"{p}v3:list:{i:012d}".encode("ascii") for i in range(ks)])]
    if stage_key == "zadd_mk_p1":
        return [("v2:zadd", [f"{p}v2:zadd:{i:012d}".encode("ascii") for i in range(ks)])]
    if stage_key == "evalsha_heavy_p1":
        keys: list[bytes] = []
        for i in range(ks):
            if tag:
                keys.append(f"{tag}:v3h:{i:012d}:h".encode("ascii"))
                keys.append(f"{tag}:v3h:{i:012d}:z".encode("ascii"))
            else:
                keys.append(f"{{v3h:{i:012d}}}:h".encode("ascii"))
                keys.append(f"{{v3h:{i:012d}}}:z".encode("ascii"))
        return [("v3h", keys)]
    return []


def clean_stage_keys(
    host: str,
    port: int,
    tag: str,
    stage_key: str,
    ks: int,
) -> dict[str, object]:
    """按有界 keyspace 确定性清理单个累积型阶段, 避免全库 SCAN 冲刷 BlockCache."""
    cli = RespClient(host, port)
    try:
        found: dict[str, int] = {}
        deleted = 0
        for name, keys in _keys_for_stage(tag, stage_key, ks):
            cnt = _delete_key_list(cli, keys)
            found[name] = cnt
            deleted += cnt
        if stage_key == "hset_hot_p16":
            key = f"{tag}:v2:hot:h" if tag else "v2:hot:h"
            hlen = int(cli.call(b"HLEN", key.encode("ascii")) or 0)
            found["v2:hot:h"] = hlen
            deleted += int(cli.call(b"DEL", key.encode("ascii")) or 0)
            if int(cli.call(b"EXISTS", key.encode("ascii")) or 0) != 0:
                raise RuntimeError(f"cleanup left hot key {key}")
        return {"found": found, "deleted": deleted, "port": port, "tag": tag}
    finally:
        cli.close()


def clean_all_accumulating(
    host: str,
    slots: list[tuple[int, str, str, str]],
    keyspaces: dict[str, int],
) -> dict[str, object]:
    """清理全部分片槽区间上的全部累积型阶段键, 并汇总发现数量."""
    found: dict[str, int] = {}
    deleted = 0
    slots_out = []
    n_slots = len(slots)
    for idx, (port, tag, _sha, _heavy) in enumerate(slots):
        slot_found: dict[str, int] = {}
        slot_deleted = 0
        for stage_key in ("lpush_p1", "zadd_mk_p1", "evalsha_heavy_p1"):
            ks = slice_count(keyspaces[stage_key], idx, n_slots)
            res = clean_stage_keys(host, port, tag, stage_key, ks)
            slot_deleted += int(res["deleted"])
            for k, v in res["found"].items():  # type: ignore[union-attr]
                slot_found[k] = slot_found.get(k, 0) + int(v)
        if idx == 0 or not tag:
            res = clean_stage_keys(host, port, tag, "hset_hot_p16", 1)
            slot_deleted += int(res["deleted"])
            for k, v in res["found"].items():  # type: ignore[union-attr]
                slot_found[k] = slot_found.get(k, 0) + int(v)
        slots_out.append({"port": port, "tag": tag, "found": slot_found, "deleted": slot_deleted})
        deleted += slot_deleted
        for k, v in slot_found.items():
            found[k] = found.get(k, 0) + v
    return {"found": found, "deleted": deleted, "slots": slots_out, "cleaned": True}
