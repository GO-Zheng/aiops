#!/usr/bin/env python3
"""向单机 AiKv 持续灌入面板观测流量.

覆盖 `monitoring/grafana/dashboards/aikv.json` 里能由客户端推动的序列:
读写命令占比, 命令延迟, 错误类型, 慢日志, Eval 缓存, Keyspace 命中/未命中,
以及把 meta / subkey 两个列族写过 MemTable 后触发的 Flush, Compaction,
Tombstone, BlockCache, TableCache 与 Bloom.

安全边界: 只使用 `{panel:<run>:<worker>}` 前缀, 并给批量键设置 TTL.
不执行 FLUSHALL, FLUSHDB, SHUTDOWN, SCRIPT FLUSH, CONFIG SET.

单机健康实例上仍然不会出现的序列: 连接拒绝, CROSSSLOT, MOVED, ASK,
TRYAGAIN, CLUSTERDOWN, READONLY, NOAUTH, WRONGPASS. 写停顿, 平凡移动和周期压缩
只在引擎自己达到阈值时才增加.
"""

from __future__ import annotations

import argparse
import json
import signal
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass, field

STOP = threading.Event()
PRINT_LOCK = threading.Lock()
SEEN_ERRORS: set[str] = set()

LUA_READ = "return redis.call('GET', KEYS[1])"
LUA_MEM = (
    "local t = {} for i = 1, 64 do t[i] = string.rep('x', 32) end "
    "return redis.call('GET', KEYS[1])"
)
LUA_SLOW = (
    "local s = 0 for i = 1, 200000 do s = s + i end "
    "return redis.call('GET', KEYS[1])"
)


def _encode_cmd(*args: object) -> bytes:
    parts = [f"*{len(args)}\r\n".encode()]
    for arg in args:
        raw = arg if isinstance(arg, bytes) else str(arg).encode()
        parts.append(f"${len(raw)}\r\n".encode() + raw + b"\r\n")
    return b"".join(parts)


def _is_err(reply: object) -> bool:
    return isinstance(reply, tuple) and reply[0] == "-"


class RespClient:
    """零依赖同步 RESP2 客户端, 支持把一轮命令一次写完."""

    def __init__(self, host: str, port: int, password: str | None) -> None:
        self.sock = socket.create_connection((host, port), timeout=15.0)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.buf = bytearray()
        if password:
            reply = self.command("AUTH", password)
            if _is_err(reply):
                raise RuntimeError(f"AUTH failed: {reply[1]}")

    def _read_line(self) -> bytes:
        while True:
            idx = self.buf.find(b"\r\n")
            if idx != -1:
                line = bytes(self.buf[:idx])
                del self.buf[: idx + 2]
                return line
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("connection closed")
            self.buf.extend(chunk)

    def read_reply(self) -> object:
        line = self._read_line()
        prefix, body = line[:1], line[1:]
        if prefix in (b"+", b"-", b":"):
            return (prefix.decode(), body.decode(errors="replace"))
        if prefix == b"$":
            size = int(body)
            if size == -1:
                return None
            while len(self.buf) < size + 2:
                self.buf.extend(self.sock.recv(65536))
            value = bytes(self.buf[:size])
            del self.buf[: size + 2]
            return value
        if prefix == b"*":
            count = int(body)
            if count == -1:
                return None
            return [self.read_reply() for _ in range(count)]
        return line

    def command(self, *args: object) -> object:
        self.sock.sendall(_encode_cmd(*args))
        return self.read_reply()

    def pipeline(self, commands: list[tuple[object, ...]]) -> list[object]:
        if not commands:
            return []
        self.sock.sendall(b"".join(_encode_cmd(*cmd) for cmd in commands))
        return [self.read_reply() for _ in commands]

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


@dataclass
class WorkerState:
    prefix: str
    payload: bytes
    batch_keys: int
    ttl: str
    retain_batches: int
    sha_read: str
    sha_mem: str
    sha_slow: str
    seq: int = 0
    live: deque[int] = field(default_factory=deque)
    stream_id: str = ""
    dump_blob: bytes | None = None


@dataclass
class Stats:
    lock: threading.Lock = field(default_factory=threading.Lock)
    rounds: int = 0
    commands: int = 0
    write_bytes: int = 0
    sample_errors: int = 0

    def add(self, rounds: int, commands: int, write_bytes: int, errors: int) -> None:
        with self.lock:
            self.rounds += rounds
            self.commands += commands
            self.write_bytes += write_bytes
            self.sample_errors += errors


def _note_unexpected(cmd: tuple[object, ...], reply: object) -> None:
    if not _is_err(reply):
        return
    text = f"{cmd[0]}: {reply[1]}"
    with PRINT_LOCK:
        if text in SEEN_ERRORS or len(SEEN_ERRORS) >= 12:
            return
        SEEN_ERRORS.add(text)
        print(f"[unexpected] {text}", flush=True)


def _require_ok(commands: list[tuple[object, ...]], replies: list[object]) -> None:
    for cmd, reply in zip(commands, replies, strict=True):
        if _is_err(reply):
            raise RuntimeError(f"{cmd[0]} failed: {reply[1]}")


def _string_keys(prefix: str, seq: int, count: int) -> list[str]:
    return [f"{prefix}:u:{seq}:{idx}" for idx in range(count)]


def _hash_keys(prefix: str, seq: int, count: int) -> list[str]:
    return [f"{prefix}:h:{seq}:{idx}" for idx in range(count)]


def _append_fill(state: WorkerState) -> tuple[list[tuple[object, ...]], int]:
    seq = state.seq
    strings = _string_keys(state.prefix, seq, state.batch_keys)
    hashes = _hash_keys(state.prefix, seq, state.batch_keys)
    mset: list[object] = ["MSET"]
    for key in strings:
        mset.extend((key, state.payload))
    commands: list[tuple[object, ...]] = [tuple(mset)]
    commands.extend(("EXPIRE", key, state.ttl) for key in strings)
    commands.extend(("HSET", key, "f", state.payload) for key in hashes)
    commands.extend(("EXPIRE", key, state.ttl) for key in hashes)
    state.live.append(seq)
    state.seq += 1
    return commands, len(state.payload) * state.batch_keys * 2


def _append_evict(state: WorkerState) -> list[tuple[object, ...]]:
    commands: list[tuple[object, ...]] = []
    while len(state.live) > state.retain_batches:
        old = state.live.popleft()
        keys = _string_keys(state.prefix, old, state.batch_keys)
        keys.extend(_hash_keys(state.prefix, old, state.batch_keys))
        commands.append(("DEL", *keys))
    return commands


def _append_strings(cmds: list[tuple[object, ...]], prefix: str, seq: int, ttl: str) -> None:
    key = f"{prefix}:cov:str"
    num = f"{prefix}:cov:num"
    nx_key = f"{prefix}:cov:nx:{seq}"
    mnx_a = f"{prefix}:mnx:{seq}:a"
    mnx_b = f"{prefix}:mnx:{seq}:b"
    cmds.extend(
        [
            ("SET", key, "panel", "EX", "900"),
            ("SETNX", nx_key, "1"),
            ("EXPIRE", nx_key, ttl),
            ("SETEX", f"{prefix}:cov:ex:{seq}", "900", "ex"),
            ("PSETEX", f"{prefix}:cov:px:{seq}", "900000", "px"),
            ("GETSET", f"{prefix}:cov:gs", str(seq)),
            ("MGET", key, f"{prefix}:cov:gs"),
            ("STRLEN", key),
            ("GETRANGE", key, "0", "2"),
            ("SUBSTR", key, "0", "2"),
            ("SETRANGE", key, "0", "P"),
            ("APPEND", f"{prefix}:cov:ap", "x"),
            ("INCR", num),
            ("INCRBY", num, "2"),
            ("DECR", num),
            ("DECRBY", num, "1"),
            ("INCRBYFLOAT", f"{prefix}:cov:flt", "0.5"),
            ("GETBIT", f"{prefix}:cov:bm", "0"),
            ("SETBIT", f"{prefix}:cov:bm", "1", "1"),
            ("BITCOUNT", f"{prefix}:cov:bm"),
            ("BITPOS", f"{prefix}:cov:bm", "1"),
            ("BITOP", "AND", f"{prefix}:cov:bm2", f"{prefix}:cov:bm", f"{prefix}:cov:bm"),
            ("BITFIELD", f"{prefix}:cov:bf", "SET", "u8", "0", "1"),
            ("BITFIELD_RO", f"{prefix}:cov:bf", "GET", "u8", "0"),
            ("MSETNX", mnx_a, "1", mnx_b, "2"),
            ("EXPIRE", mnx_a, ttl),
            ("EXPIRE", mnx_b, ttl),
            ("SET", f"{prefix}:cov:un", "1"),
            ("UNLINK", f"{prefix}:cov:un"),
        ]
    )


def _append_collections(cmds: list[tuple[object, ...]], prefix: str, seq: int) -> None:
    member = f"m{seq % 32:02d}"
    cmds.extend(
        [
            ("HSET", f"{prefix}:cov:hash", member, "v", "n", "1"),
            ("HMSET", f"{prefix}:cov:hash", "k", "v"),
            ("HSETNX", f"{prefix}:cov:hash", "keep", "1"),
            ("HGET", f"{prefix}:cov:hash", member),
            ("HMGET", f"{prefix}:cov:hash", member, "n"),
            ("HEXISTS", f"{prefix}:cov:hash", "keep"),
            ("HLEN", f"{prefix}:cov:hash"),
            ("HKEYS", f"{prefix}:cov:hash"),
            ("HVALS", f"{prefix}:cov:hash"),
            ("HGETALL", f"{prefix}:cov:hash"),
            ("HINCRBY", f"{prefix}:cov:hash", "n", "1"),
            ("HINCRBYFLOAT", f"{prefix}:cov:hash", "n", "0.5"),
            ("HDEL", f"{prefix}:cov:hash", member),
            ("LPUSH", f"{prefix}:cov:list", "pivot"),
            ("LPUSHX", f"{prefix}:cov:list", "lx"),
            ("RPUSH", f"{prefix}:cov:list", member),
            ("RPUSHX", f"{prefix}:cov:list", "rx"),
            ("LRANGE", f"{prefix}:cov:list", "0", "8"),
            ("LINDEX", f"{prefix}:cov:list", "0"),
            ("LLEN", f"{prefix}:cov:list"),
            ("LINSERT", f"{prefix}:cov:list", "BEFORE", "pivot", "pre"),
            ("LSET", f"{prefix}:cov:list", "0", "top"),
            ("LREM", f"{prefix}:cov:list", "1", member),
            ("LPOP", f"{prefix}:cov:list"),
            ("RPOP", f"{prefix}:cov:list"),
            ("LTRIM", f"{prefix}:cov:list", "0", "24"),
            ("SADD", f"{prefix}:cov:set", member, "keep"),
            ("SISMEMBER", f"{prefix}:cov:set", "keep"),
            ("SMISMEMBER", f"{prefix}:cov:set", "keep", member),
            ("SMEMBERS", f"{prefix}:cov:set"),
            ("SCARD", f"{prefix}:cov:set"),
            ("SRANDMEMBER", f"{prefix}:cov:set", "2"),
            ("SSCAN", f"{prefix}:cov:set", "0", "COUNT", "8"),
            ("SREM", f"{prefix}:cov:set", member),
            ("SPOP", f"{prefix}:cov:set"),
            ("SADD", f"{prefix}:cov:set", "keep"),
        ]
    )


def _append_zset_stream(cmds: list[tuple[object, ...]], state: WorkerState) -> int:
    prefix = state.prefix
    member = f"m{state.seq % 32:02d}"
    zkey = f"{prefix}:cov:z"
    skey = f"{prefix}:cov:stream"
    cmds.extend(
        [
            ("ZADD", zkey, str(state.seq % 100), member, "0", "a", "1", "b"),
            ("ZSCORE", zkey, member),
            ("ZMSCORE", zkey, member, "a"),
            ("ZRANK", zkey, "a"),
            ("ZREVRANK", zkey, "b"),
            ("ZRANGE", zkey, "0", "5"),
            ("ZREVRANGE", zkey, "0", "5"),
            ("ZRANGEBYSCORE", zkey, "-inf", "+inf", "LIMIT", "0", "5"),
            ("ZREVRANGEBYSCORE", zkey, "+inf", "-inf", "LIMIT", "0", "5"),
            ("ZRANGEBYLEX", zkey, "-", "+", "LIMIT", "0", "5"),
            ("ZREVRANGEBYLEX", zkey, "+", "-", "LIMIT", "0", "5"),
            ("ZLEXCOUNT", zkey, "-", "+"),
            ("ZCARD", zkey),
            ("ZCOUNT", zkey, "-inf", "+inf"),
            ("ZINCRBY", zkey, "1", member),
            ("ZPOPMIN", zkey),
            ("ZPOPMAX", zkey),
            ("ZADD", zkey, "0", "a", "1", "b"),
            ("ZREM", zkey, member),
            ("ZREMRANGEBYLEX", zkey, "[~", "[~~"),
            ("ZREMRANGEBYRANK", zkey, "80", "100"),
            ("ZREMRANGEBYSCORE", zkey, "1000", "2000"),
        ]
    )
    if state.stream_id:
        cmds.append(("XDEL", skey, state.stream_id))
    xadd_at = len(cmds)
    cmds.extend(
        [
            ("XADD", skey, "*", "f", str(state.seq)),
            ("XLEN", skey),
            ("XRANGE", skey, "-", "+"),
            ("XREVRANGE", skey, "+", "-"),
        ]
    )
    return xadd_at


def _append_json(cmds: list[tuple[object, ...]], prefix: str) -> None:
    key = f"{prefix}:cov:json"
    doc = '{"n":1,"s":"abc","a":[1],"o":{"k":1}}'
    cmds.extend(
        [
            ("JSON.SET", key, "$", doc),
            ("JSON.GET", key, "$"),
            ("JSON.MGET", key, "$.n"),
            ("JSON.TYPE", key, "$.s"),
            ("JSON.STRLEN", key, "$.s"),
            ("JSON.ARRLEN", key, "$.a"),
            ("JSON.OBJLEN", key, "$.o"),
            ("JSON.NUMINCRBY", key, "$.n", "1"),
            ("JSON.ARRAPPEND", key, "$.a", "2"),
            ("JSON.UPDATE", key, "$", "$.n", "3", ""),
            ("JSON.MSET", key, "$.s", '"panel"'),
            ("JSON.DEL", key, "$.s"),
        ]
    )


def _append_keys_and_scripts(cmds: list[tuple[object, ...]], state: WorkerState) -> int:
    prefix = state.prefix
    small = f"{prefix}:cov:small"
    restored = f"{prefix}:cov:restored"
    atom = json.dumps(
        [["SET", f"{prefix}:cov:atom1", "1"], ["INCR", f"{prefix}:cov:atom2"]]
    )
    cmds.extend(
        [
            ("SET", small, "x", "EX", "900"),
            ("EXISTS", small, f"{prefix}:cov:str"),
            ("TYPE", small),
            ("TTL", small),
            ("PTTL", small),
            ("EXPIRE", f"{prefix}:cov:ap", state.ttl),
            ("PEXPIRE", f"{prefix}:cov:ap", "900000"),
            ("EXPIREAT", f"{prefix}:cov:gs", "4102444800"),
            ("PEXPIREAT", f"{prefix}:cov:gs", "4102444800000"),
            ("PERSIST", f"{prefix}:cov:gs"),
            ("SCAN", "0", "MATCH", f"{prefix}:cov:*", "COUNT", "20"),
            ("DUMP", small),
        ]
    )
    dump_at = len(cmds) - 1
    if state.dump_blob is not None:
        cmds.append(("RESTORE", restored, "600000", state.dump_blob, "REPLACE"))
    cmds.extend(
        [
            ("EVAL", LUA_READ, "1", small),
            ("EVALSHA", state.sha_read, "1", small),
            ("EVAL_RO", LUA_READ, "1", small),
            ("EVALSHA_RO", state.sha_read, "1", small),
            ("EVALSHA", state.sha_mem, "1", small),
            ("SCRIPT", "EXISTS", state.sha_read),
            ("ATOM.EXEC", atom),
            ("PUBLISH", f"{prefix}:ch", "m"),
            ("PING",),
            ("ECHO", "ok"),
            ("TIME",),
            ("DBSIZE",),
        ]
    )
    return dump_at


def _append_errors(cmds: list[tuple[object, ...]], state: WorkerState) -> None:
    prefix = state.prefix
    cmds.extend(
        [
            ("HGET", f"{prefix}:cov:str", "f"),
            ("INCR", f"{prefix}:cov:str"),
            ("EVALSHA", "0" * 40, "0"),
            ("MGET", "{panel-a}:x", "{panel-b}:x"),
            ("GET",),
            ("PANEL_NO_SUCH", "1"),
        ]
    )
    if state.dump_blob is not None:
        cmds.append(("RESTORE", f"{prefix}:cov:restored", "600000", state.dump_blob))
    if state.seq % 8 == 0:
        cmds.append(("CLUSTER", "INFO"))


def _append_cold_reads(cmds: list[tuple[object, ...]], state: WorkerState) -> None:
    if not state.live:
        return
    old = state.live[0]
    cmds.extend(
        [
            ("GET", f"{state.prefix}:u:{old}:0"),
            ("MGET", f"{state.prefix}:u:{old}:0", f"{state.prefix}:u:{old}:1"),
            ("HGET", f"{state.prefix}:h:{old}:0", "f"),
            ("GET", f"{state.prefix}:miss:{state.seq}"),
        ]
    )


def _remember_side_effects(
    state: WorkerState,
    commands: list[tuple[object, ...]],
    replies: list[object],
    dump_at: int,
    xadd_at: int,
) -> None:
    dump_reply = replies[dump_at]
    if isinstance(dump_reply, bytes):
        state.dump_blob = dump_reply
    xadd_reply = replies[xadd_at]
    if isinstance(xadd_reply, bytes):
        state.stream_id = xadd_reply.decode()
    for cmd, reply in zip(commands, replies, strict=True):
        _note_unexpected(cmd, reply)


def _load_scripts(client: RespClient) -> tuple[str, str, str]:
    loaded = [
        client.command("SCRIPT", "LOAD", script) for script in (LUA_READ, LUA_MEM, LUA_SLOW)
    ]
    shas: list[str] = []
    for reply in loaded:
        if not isinstance(reply, bytes):
            raise RuntimeError(f"SCRIPT LOAD failed: {reply}")
        shas.append(reply.decode())
    return shas[0], shas[1], shas[2]


def _run_round(client: RespClient, state: WorkerState, slow: bool) -> tuple[int, int, int]:
    fill, written = _append_fill(state)
    evict = _append_evict(state)
    _require_ok(fill, client.pipeline(fill + evict)[: len(fill)])
    commands: list[tuple[object, ...]] = []
    _append_cold_reads(commands, state)
    _append_strings(commands, state.prefix, state.seq, state.ttl)
    _append_collections(commands, state.prefix, state.seq)
    xadd_at = _append_zset_stream(commands, state)
    _append_json(commands, state.prefix)
    dump_at = _append_keys_and_scripts(commands, state)
    if slow:
        commands.append(("EVALSHA", state.sha_slow, "1", f"{state.prefix}:cov:small"))
    sample_end = len(commands)
    _append_errors(commands, state)
    replies = client.pipeline(commands)
    errors = sum(1 for reply in replies[sample_end:] if _is_err(reply))
    _remember_side_effects(state, commands[:sample_end], replies[:sample_end], dump_at, xadd_at)
    return len(fill) + len(evict) + len(commands), written, errors


def _worker(wid: int, args: argparse.Namespace, run_id: str, stats: Stats) -> None:
    prefix = f"{{panel:{run_id}:{wid}}}"
    payload = b"p" * (max(1, args.payload_kb) * 1024)
    per_batch = max(1, len(payload) * args.write_batch_keys * 2)
    # retain-mb 是所有连接合计, 避免 8 个连接各自堆满把 2g 容器撑爆.
    total_bytes = max(1, args.retain_mb) * 1024 * 1024
    retain_bytes = max(per_batch, total_bytes // args.clients)
    client: RespClient | None = None
    state: WorkerState | None = None
    while not STOP.is_set():
        try:
            if client is None or state is None:
                client = RespClient(args.host, args.port, args.password)
                sha_read, sha_mem, sha_slow = _load_scripts(client)
                state = WorkerState(
                    prefix,
                    payload,
                    args.write_batch_keys,
                    str(args.ttl),
                    max(1, retain_bytes // per_batch),
                    sha_read,
                    sha_mem,
                    sha_slow,
                )
            commands, written, errors = _run_round(client, state, wid == 0 and state.seq % 12 == 0)
            stats.add(1, commands, written, errors)
            if args.interval > 0 and STOP.wait(args.interval):
                break
        except Exception as exc:
            with PRINT_LOCK:
                print(f"[worker {wid}] {exc}", flush=True)
            if client is not None:
                client.close()
            client = None
            if STOP.wait(0.5):
                break
    if client is not None:
        client.close()


def _churn(args: argparse.Namespace) -> None:
    while not STOP.is_set():
        opened: list[RespClient] = []
        try:
            for _ in range(4):
                client = RespClient(args.host, args.port, args.password)
                client.command("PING")
                opened.append(client)
            if STOP.wait(1.0):
                break
        except Exception as exc:
            with PRINT_LOCK:
                print(f"[churn] {exc}", flush=True)
            if STOP.wait(1.0):
                break
        finally:
            for client in opened:
                client.close()
        STOP.wait(0.5)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="AiKv 面板观测灌数")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=6379)
    parser.add_argument("--password", default=None)
    parser.add_argument("--interval", type=float, default=0.0, help="每轮额外间隔秒数")
    parser.add_argument("--duration", type=float, default=0.0, help="0 表示一直运行到 Ctrl-C")
    parser.add_argument("--clients", type=int, default=8)
    parser.add_argument("--payload-kb", type=int, default=4, help="单键 Value 大小")
    parser.add_argument("--write-batch-keys", type=int, default=16, help="每轮唯一字符串/哈希个数")
    parser.add_argument("--retain-mb", type=int, default=384, help="全连接合计保留的数据上限")
    parser.add_argument("--ttl", type=int, default=900)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    if args.clients < 1 or args.write_batch_keys < 2 or args.ttl < 1:
        raise SystemExit("clients >= 1, write-batch-keys >= 2, ttl >= 1")
    signal.signal(signal.SIGINT, lambda *_: STOP.set())
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    run_id = str(int(time.time()))
    stats = Stats()
    workers = [
        threading.Thread(target=_worker, args=(idx, args, run_id, stats), daemon=True)
        for idx in range(args.clients)
    ]
    churn = threading.Thread(target=_churn, args=(args,), daemon=True)
    print(
        f"[start] {args.host}:{args.port} clients={args.clients} "
        f"payload={args.payload_kb}KB batch={args.write_batch_keys} "
        f"retain={args.retain_mb}MB ttl={args.ttl}s"
    )
    started = time.time()
    for worker in workers:
        worker.start()
    churn.start()
    while any(worker.is_alive() for worker in workers):
        if args.duration > 0 and time.time() - started >= args.duration:
            STOP.set()
            break
        time.sleep(2.0)
        with stats.lock:
            print(
                f"[run] rounds={stats.rounds} cmds={stats.commands} "
                f"write_mb={stats.write_bytes / 1048576:.1f} sample_err={stats.sample_errors}",
                flush=True,
            )
    STOP.set()
    for worker in workers:
        worker.join(timeout=3.0)
    with stats.lock:
        print(
            f"[done] elapsed={time.time() - started:.1f}s rounds={stats.rounds} "
            f"cmds={stats.commands} write_mb={stats.write_bytes / 1048576:.1f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
