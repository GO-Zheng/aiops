"""记录 v3.1-fixed 压测环境, 解析 P999, 采集 cgroup/CPU 资源并生成多库对比报告."""

from __future__ import annotations

import json
import math
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

SPEC_VERSION = "v3.1-fixed"
LOAD_SATURATION_PCT = 85.0

INFO_KEYS = (
    "aikv_version",
    "aidb_version",
    "aikv_git_sha1",
    "kvrocks_version",
    "version",
    "kvrocks_git_sha1",
    "git_sha1",
    "rocksdb_version",
    "redis_version",
    "redis_mode",
    "sync_wal",
    "os",
    "arch_bits",
)

ERROR_MARKERS = (
    "MOVED",
    "ASK ",
    "CROSSSLOT",
    "NOSCRIPT",
    "WRONGTYPE",
    "CLUSTERDOWN",
    "READONLY",
    "TRYAGAIN",
    "LOADING",
    "OOM ",
    "NOREPLICAS",
    "EXECABORT",
    "NOAUTH",
    "WRONGPASS",
    "MASTERDOWN",
    "UNKNOWN COMMAND",
    "COULD NOT CONNECT",
    "CONNECTION REFUSED",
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


def detect_engine(server_info: dict[str, str], requested: str) -> str:
    """根据参数或 `INFO` 自动识别被测数据库引擎."""
    if requested and requested != "auto":
        return requested
    if "aikv_version" in server_info:
        return "aikv"
    ver = server_info.get("kvrocks_version") or server_info.get("version")
    if ver:
        return f"kvrocks-{ver}"
    return "unknown"


def detect_bench_error(output: str) -> str:
    """检查 `redis-benchmark` 输出中是否包含服务端或连接错误."""
    for line in output.splitlines():
        text = line.strip()
        if not text:
            continue
        upper = text.upper()
        if upper.startswith(("ERR ", "ERROR", "(ERROR)")) or any(m in upper for m in ERROR_MARKERS):
            return text[:300]
    return ""


def parse_bench(output: str) -> dict[str, float]:
    """解析 `redis-benchmark --precision 2` 全量输出 (含 `P999` 与 `Max`)."""
    qps = duration = avg = p50 = p95 = p99 = p999 = maximum = 0.0
    if m_dur := re.search(r"([\d.]+)\s+requests completed in\s+([\d.]+)\s+seconds", output, re.I):
        duration = float(m_dur.group(2))
    m_qps = re.search(r"throughput summary:\s*([\d.]+)\s*requests per second", output, re.I)
    if m_qps:
        qps = float(m_qps.group(1))
    lat_pat = (
        r"latency summary \(msec\):\s*\n\s*avg\s+min\s+p50\s+p95\s+p99\s+max\s*\n"
        r"\s*([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)"
    )
    if m_lat := re.search(lat_pat, output, re.I):
        avg, _, p50, p95, p99, maximum = (float(v) for v in m_lat.groups())
    for line in output.splitlines():
        if m_pct := re.match(r"\s*([\d.]+)%\s*<=\s*([\d.]+)\s*milliseconds", line):
            pct, val = float(m_pct.group(1)), float(m_pct.group(2))
            if 99.8 <= pct <= 99.95:
                p999 = val
    if p999 == 0.0:
        p999 = maximum if maximum > 0 else p99
    if qps <= 0:
        raise RuntimeError(output[-400:])
    return {
        "qps": qps,
        "duration_s": duration,
        "avg_ms": avg,
        "p50_ms": p50,
        "p95_ms": p95,
        "p99_ms": p99,
        "p999_ms": p999,
        "max_ms": maximum,
    }


def parse_cpuset(spec: str) -> list[str]:
    """解析 `0-1,4` 格式核列表为 `['cpu0', 'cpu1', 'cpu4']`."""
    cores: list[int] = []
    for part in spec.split(","):
        item = part.strip()
        if not item:
            continue
        if "-" in item:
            lo, hi = item.split("-", 1)
            cores.extend(range(int(lo), int(hi) + 1))
        else:
            cores.append(int(item))
    return [f"cpu{c}" for c in sorted(set(cores))]


def _read_proc_stat(load_cpus: list[str]) -> dict[str, tuple[int, int, int]]:
    """读取 `/proc/stat` 的整机 `cpu` 与指定 `load_cpus` 计数 `(total, idle, iowait)`."""
    wanted = {"cpu", *load_cpus}
    out: dict[str, tuple[int, int, int]] = {}
    stat_path = Path("/proc/stat")
    if not stat_path.is_file():
        return out
    for line in stat_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = line.split()
        if not parts or parts[0] not in wanted:
            continue
        nums = [int(x) for x in parts[1:]]
        idle = nums[3] if len(nums) > 3 else 0
        iowait = nums[4] if len(nums) > 4 else 0
        out[parts[0]] = (sum(nums), idle + iowait, iowait)
    return out


def _calc_proc_pct(before: dict[str, tuple[int, int, int]], after: dict[str, tuple[int, int, int]], keys: list[str]) -> tuple[float, float]:
    d_total = d_idle = d_iowait = 0
    for k in keys:
        b = before.get(k)
        a = after.get(k)
        if b and a:
            d_total += max(a[0] - b[0], 0)
            d_idle += max(a[1] - b[1], 0)
            d_iowait += max(a[2] - b[2], 0)
    if d_total <= 0:
        return 0.0, 0.0
    cpu_pct = round(max(d_total - d_idle, 0) / d_total * 100.0, 1)
    iowait_pct = round(d_iowait / d_total * 100.0, 1)
    return cpu_pct, iowait_pct


def _read_kv_file(path: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def _read_int_file(path: Path) -> int:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


class ResourceMonitor:
    """本地 cgroup v2 与 `/proc/stat` 资源采样器."""

    def __init__(self, containers: list[str], load_cpuset: str) -> None:
        self.cgroups: dict[str, Path] = {}
        self.load_cpus = parse_cpuset(load_cpuset) if load_cpuset else []
        for name in containers:
            cg = self._discover_one(name)
            if cg is not None:
                self.cgroups[name] = cg

    @staticmethod
    def _discover_one(container: str) -> Path | None:
        if not shutil.which("docker"):
            return None
        res = subprocess.run(
            ["docker", "inspect", "-f", "{{.Id}}", container],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode != 0:
            return None
        cid = res.stdout.strip()
        if not cid:
            return None
        for cand in (
            Path(f"/sys/fs/cgroup/system.slice/docker-{cid}.scope"),
            Path(f"/sys/fs/cgroup/docker/{cid}"),
        ):
            if (cand / "cpu.stat").is_file():
                return cand
        return None

    def _read_cgroups(self, reset_peak: bool) -> dict[str, dict[str, int]]:
        snap: dict[str, dict[str, int]] = {}
        for name, cg in self.cgroups.items():
            if reset_peak:
                try:
                    (cg / "memory.peak").write_text("0", encoding="utf-8")
                except OSError:
                    pass
            cpu_stat = _read_kv_file(cg / "cpu.stat")
            mem_stat = _read_kv_file(cg / "memory.stat")
            snap[name] = {
                "usage_usec": cpu_stat.get("usage_usec", 0),
                "nr_periods": cpu_stat.get("nr_periods", 0),
                "nr_throttled": cpu_stat.get("nr_throttled", 0),
                "mem_current": _read_int_file(cg / "memory.current"),
                "mem_peak": _read_int_file(cg / "memory.peak"),
                "mem_anon": mem_stat.get("anon", 0),
                "mem_file": mem_stat.get("file", 0),
            }
        return snap

    def snapshot_start(self) -> dict[str, Any]:
        return {
            "cgroups": self._read_cgroups(reset_peak=True),
            "proc": _read_proc_stat(self.load_cpus),
        }

    def snapshot_end(self, start: dict[str, Any], wall_s: float) -> dict[str, Any]:
        end_proc = _read_proc_stat(self.load_cpus)
        end_cg = self._read_cgroups(reset_peak=False)
        host_cpu, host_iowait = _calc_proc_pct(start["proc"], end_proc, ["cpu"])
        load_keys = self.load_cpus if self.load_cpus else ["cpu"]
        load_cpu, _ = _calc_proc_pct(start["proc"], end_proc, load_keys)

        per_container: dict[str, dict[str, float]] = {}
        cpu_sum = peak_sum = anon_sum = 0.0
        max_thr_pct = 0.0
        for name, after in end_cg.items():
            before = start["cgroups"].get(name, {})
            d_us = max(after["usage_usec"] - before.get("usage_usec", 0), 0)
            cpu_pct = round(d_us / (wall_s * 1_000_000.0) * 100.0, 1) if wall_s > 0 else 0.0
            d_per = max(after["nr_periods"] - before.get("nr_periods", 0), 0)
            d_thr = max(after["nr_throttled"] - before.get("nr_throttled", 0), 0)
            thr_pct = round(d_thr / d_per * 100.0, 1) if d_per > 0 else 0.0
            peak_mb = round(max(after["mem_peak"], after["mem_current"]) / 1_048_576.0, 1)
            anon_mb = round(after["mem_anon"] / 1_048_576.0, 1)
            per_container[name] = {
                "cpu_pct": cpu_pct,
                "throttled_pct": thr_pct,
                "mem_peak_mb": peak_mb,
                "mem_anon_mb": anon_mb,
            }
            cpu_sum += cpu_pct
            peak_sum += peak_mb
            anon_sum += anon_mb
            max_thr_pct = max(max_thr_pct, thr_pct)

        return {
            "host_cpu_pct": host_cpu,
            "host_iowait_pct": host_iowait,
            "load_cpu_pct": load_cpu,
            "load_saturated": load_cpu >= LOAD_SATURATION_PCT,
            "db_cpu_pct_sum": round(cpu_sum, 1),
            "db_mem_peak_mb_sum": round(peak_sum, 1),
            "db_mem_anon_mb_sum": round(anon_sum, 1),
            "db_throttled_pct_max": max_thr_pct,
            "containers": per_container,
        }


def collect_env(
    info_text: str,
    *,
    engine: str,
    image: str,
    image_digest: str,
    aikv_rev: str,
    aidb_rev: str,
    cpus: str,
    memory: str,
    containers: list[str],
    db_cpuset: str,
    load_cpuset: str,
    skip_seed: bool,
    slot_ranges_count: int,
) -> dict[str, Any]:
    """汇总工具版本, 服务端信息, 镜像摘要与物理隔离配额."""
    server = parse_info(info_text)
    resolved_engine = detect_engine(server, engine)
    return {
        "spec_version": SPEC_VERSION,
        "engine": resolved_engine,
        "redis_benchmark": benchmark_version(),
        "redis_benchmark_path": shutil.which("redis-benchmark") or "",
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "load_host": socket.gethostname(),
        "server": server,
        "image": image,
        "image_digest": image_digest,
        "aikv_rev": aikv_rev,
        "aidb_rev": aidb_rev,
        "cpus": cpus,
        "memory": memory,
        "container_count": len(containers),
        "containers": containers,
        "db_cpuset": db_cpuset,
        "load_cpuset": load_cpuset,
        "skip_seed": skip_seed,
        "slot_ranges_count": slot_ranges_count,
        "uid": os.getuid(),
    }


def _run_label(run: dict[str, Any]) -> str:
    env = run.get("env") or {}
    eng = env.get("engine") or "unknown"
    mode = run.get("mode") or "-"
    return f"{eng} ({mode})"


def _check_alignment(runs: list[dict[str, Any]]) -> str:
    envs = [r.get("env") or {} for r in runs]
    if any(not e for e in envs):
        return "结果缺少环境记录, 不能确认测试工具一致."
    if any(e.get("spec_version") != SPEC_VERSION for e in envs):
        return f"压测口径不一致, 要求 spec_version={SPEC_VERSION}."
    if len({e.get("redis_benchmark") for e in envs}) > 1:
        return "redis-benchmark 版本不一致, 不能对比."
    if any(not r.get("cleanup_done") for r in runs):
        return "起始数据未完成累积键清理, 不能对比."
    modes = {r.get("mode") for r in runs}
    if len(modes) == 1:
        quotas = {(e.get("cpus"), e.get("memory"), e.get("container_count")) for e in envs}
        if len(quotas) > 1:
            return f"同模式下物理配额未对齐: {sorted(quotas)}."
    return ""


def _weighted_geomean(stages: list[dict[str, Any]], base: dict[str, Any], target: dict[str, Any]) -> float | None:
    num = den = 0.0
    for stage in stages:
        if stage["group"] != "p0" or stage["weight"] <= 0:
            continue
        b = base["stages"].get(stage["key"], {})
        t = target["stages"].get(stage["key"], {})
        if not b.get("supported") or not t.get("supported"):
            return None
        if b.get("qps", 0) <= 0 or t.get("qps", 0) <= 0:
            return None
        num += stage["weight"] * math.log(t["qps"] / b["qps"])
        den += stage["weight"]
    return math.exp(num / den) if den > 0 else None


def _format_env_table(runs: list[dict[str, Any]]) -> list[str]:
    lines = [
        "## 测试环境与物理资源对齐",
        "",
        "| 维度 | " + " | ".join(_run_label(r) for r in runs) + " |",
        "| :--- | " + " | ".join(":---" for _ in runs) + " |",
    ]
    rows: list[tuple[str, list[str]]] = []
    specs = [
        ("镜像", lambda r, e: f"`{e.get('image', '-')}`"),
        ("镜像 ID", lambda r, e: f"`{str(e.get('image_digest', '-'))[:19]}`"),
        ("源码 Rev", lambda r, e: f"`aikv={e.get('aikv_rev', '-')}` `aidb={e.get('aidb_rev', '-')}`"),
        ("服务端版本", lambda r, e: _server_ver_str(e.get("server") or {})),
        ("容器配额", lambda r, e: f"`{e.get('container_count', 0)} x {e.get('cpus', '-')}C / {e.get('memory', '-')}`"),
        ("绑核 (DB / Load)", lambda r, e: f"`{e.get('db_cpuset', '-')}` / `{e.get('load_cpuset', '-')}`"),
        ("槽区间数", lambda r, e: f"`{e.get('slot_ranges_count', '-')}`"),
        ("压测工具", lambda r, e: f"`{e.get('redis_benchmark', '-')}`"),
        ("清理前累积键", lambda r, e: f"`{r.get('data_state', {}).get('found', '-')}`"),
    ]
    for title, fn in specs:
        vals = [fn(r, r.get("env") or {}) for r in runs]
        rows.append((title, vals))
    for title, vals in rows:
        lines.append(f"| {title} | " + " | ".join(vals) + " |")
    lines.append("")
    return lines


def _server_ver_str(srv: dict[str, str]) -> str:
    if "aikv_version" in srv:
        return f"`aikv {srv.get('aikv_version', '-')}` / `aidb {srv.get('aidb_version', '-')}` (`sync_wal={srv.get('sync_wal', '-')}`)"
    kv_ver = srv.get("kvrocks_version") or srv.get("version") or "-"
    kv_sha = srv.get("kvrocks_git_sha1") or srv.get("git_sha1") or "-"
    return f"`kvrocks {kv_ver}` (`{kv_sha}`)"


def _format_stage_table(stages: list[dict[str, Any]], runs: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    base = runs[0]
    headers = [_run_label(base) + " QPS (P50/P99/P999 ms)"]
    for r in runs[1:]:
        headers.append(f"{_run_label(r)} QPS (P50/P99/P999 ms) / 比值")
    lines = [
        "## 阶段性能对比",
        "",
        "| 组别 | 权重 | 场景 | " + " | ".join(headers) + " |",
        "| :--- | ---: | :--- | " + " | ".join("---:" for _ in headers) + " |",
    ]
    sat_notes: list[str] = []
    for stage in stages:
        b = base["stages"].get(stage["key"], {})
        cells = [_fmt_cell(b, None)]
        for r in runs[1:]:
            t = r["stages"].get(stage["key"], {})
            cells.append(_fmt_cell(t, b.get("qps") if b.get("supported") else None))
        for r in runs:
            res = r["stages"].get(stage["key"], {}).get("resources") or {}
            if res.get("load_saturated"):
                sat_notes.append(f"- 饱和告警: `{_run_label(r)}` 阶段 `{stage['key']}` `load_cpu_pct={res.get('load_cpu_pct')}%`")
        w = f"{stage['weight']:.2f}" if stage["weight"] else "-"
        lines.append(f"| {stage['group']} | {w} | {stage['label']} | " + " | ".join(cells) + " |")
    lines.append("")
    return lines, sat_notes


def _fmt_cell(item: dict[str, Any], base_qps: float | None) -> str:
    if not item or not item.get("supported"):
        return "SKIP" if item.get("skipped") else "-"
    qps = item["qps"]
    lat = f"{item['p50_ms']:.2f}/{item['p99_ms']:.2f}/{item.get('p999_ms', item['p99_ms']):.2f}"
    if base_qps and base_qps > 0:
        return f"`{qps:.0f}` ({lat}) / `{qps / base_qps:.2f}x`"
    return f"`{qps:.0f}` ({lat})"


def _format_resource_summary(runs: list[dict[str, Any]]) -> list[str]:
    lines = [
        "## 资源占用峰值摘要",
        "",
        "| 实例 | 峰值 DB CPU% | 峰值 Load CPU% | 峰值容器内存 MB | 峰值 Anon MB | 最大 Throttle% |",
        "| :--- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in runs:
        res_list = [
            v.get("resources")
            for v in (r.get("stages") or {}).values()
            if isinstance(v, dict) and v.get("resources")
        ]
        if not res_list:
            lines.append(f"| {_run_label(r)} | - | - | - | - | - |")
            continue
        db_cpu = max(x.get("db_cpu_pct_sum", 0.0) for x in res_list)
        load_cpu = max(x.get("load_cpu_pct", 0.0) for x in res_list)
        mem_pk = max(x.get("db_mem_peak_mb_sum", 0.0) for x in res_list)
        mem_an = max(x.get("db_mem_anon_mb_sum", 0.0) for x in res_list)
        thr = max(x.get("db_throttled_pct_max", 0.0) for x in res_list)
        lines.append(f"| {_run_label(r)} | {db_cpu:.1f}% | {load_cpu:.1f}% | {mem_pk:.1f} | {mem_an:.1f} | {thr:.1f}% |")
    lines.append("")
    return lines


def compare_runs(args: Any, stages: list[dict[str, Any]]) -> int:
    """写出 2~N 份压测结果的横向对比报告. 环境不一致或 P0 不完整时返回 1."""
    runs = []
    for path in args.inputs:
        with open(path, encoding="utf-8") as fh:
            runs.append(json.load(fh))
    if len(runs) < 2:
        raise SystemExit("compare requires at least 2 result JSON files")

    mismatch = _check_alignment(runs)
    stage_lines, sat_notes = _format_stage_table(stages, runs)
    lines = [
        f"# v3.1 基准对比报告 (`{SPEC_VERSION}`)",
        "",
        "> 持久化语义说明: 单机三库均为非同步 WAL (`sync_wal=false` / `rocksdb.write_options.sync no`); 集群模式 `AiKv` 走 `16 DataGroup` `RF=3` 强一致 Multi-Raft (`RaftLogDB` 多数派 fsync), `Kvrocks` 走 `3M3S` 异步主从 (`RF=2`, 无 fsync). 集群 QPS = 总请求数 / 最慢槽区间耗时, P50 按请求数加权, P99/P999 取最差槽区间.",
        "",
        *_format_env_table(runs),
        *stage_lines,
        *_format_resource_summary(runs),
    ]
    if sat_notes:
        lines.extend(["## 负载端饱和告警", "", *sat_notes, ""])

    ok = True
    lines.append("## P0 加权几何均值")
    lines.append("")
    if mismatch:
        lines.append(f"- 门禁失败: {mismatch}")
        ok = False
    else:
        base = runs[0]
        for r in runs[1:]:
            ratio = _weighted_geomean(stages, base, r)
            if ratio is None:
                lines.append(f"- `{_run_label(r)}` / `{_run_label(base)}`: P0 阶段不完整, 无法计算.")
                ok = False
            else:
                lines.append(f"- `{_run_label(r)}` / `{_run_label(base)}`: **`{ratio:.3f}x`**")
    text = "\n".join(lines) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"WROTE {args.out}", flush=True)
    else:
        sys.stdout.write(text)
    return 0 if ok else 1
