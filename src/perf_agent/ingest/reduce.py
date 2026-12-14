from __future__ import annotations

import csv
import json
import os
import re
import statistics
import subprocess
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from perf_agent.ingest.identity import segment_key, thread_role, trace_content_hash
from perf_agent.ingest.paths import (
    BUDGET_MS,
    CONFIGS,
    LLVM_BIN,
    SIMPLEPERF_WIN,
    SYMBOLS_ZIP,
    TRACE_PROCESSOR,
    UNITY_BUILD_CACHE,
)
from perf_agent.ingest.present_pipeline import FrameSpan, compute_present_pipeline
from perf_agent.ingest.symbols import ensure_session_symbols

DEFAULT_SYMBOLS_ZIP = SYMBOLS_ZIP
FS_SEGMENT_NAMES = {0: "menu", 1: "explore", 2: "boss_phase2", 3: "boss_ult"}
from perf_agent.ingest.quality import evaluate
from perf_agent.ingest.perf_import import dump_perf_proto
from perf_agent.ingest.perf_frames import (
    Frame as PerfFrame,
    attribute_samples,
    load_line_map,
    load_method_map,
    samples_from_script,
    samples_from_trace,
)
from perf_agent.ingest.simpleperf import report_dsos
from perf_agent.ingest.snapdragon import CounterSample, aggregate_window, find_csvs, parse_csv
from perf_agent.ingest.streamline import find_streamline_csv, has_apc_capture, parse_streamline_csv
from perf_agent.ingest.trace_processor import TraceProcessorError, query_csv as _tp_qc
from perf_agent.ingest.fssession import FsSession
from perf_agent.models import SessionMetrics


# ── A10：让 reduce.py 走 warm session + 读 fs_* 固定口径视图 ──
# 激活一个 trace 的 warm session 后，所有查询复用同一个已加载 trace 的进程
# （trace 只解析一次），能查 fs_* 视图的查询直接查视图，其余仍查标准库原始表。
_ACTIVE_SESSIONS: dict[str, FsSession] = {}


def _trace_key(trace: Path) -> str:
    return str(Path(trace).resolve())


def _has_session(trace: Path) -> bool:
    return _trace_key(trace) in _ACTIVE_SESSIONS


def _activate_session(trace: Path, tp: Path | None) -> None:
    """为当前 trace 启动/复用 warm session，并建立一次 fs_* 视图。失败则全程回退。"""
    try:
        sess = FsSession.get(Path(tp or TRACE_PROCESSOR), trace)
        _ACTIVE_SESSIONS[_trace_key(trace)] = sess
    except TraceProcessorError:
        _ACTIVE_SESSIONS.pop(_trace_key(trace), None)


def _deactivate_session(trace: Path) -> None:
    _ACTIVE_SESSIONS.pop(_trace_key(trace), None)


def query_csv(trace: Path, sql: str, *, tp: Path | None = None) -> list[dict[str, str]]:
    """优先走 warm session（trace 只解析一次、fs_* 视图可用）；无 session 时退化为一次性 _tp_qc。"""
    sess = _ACTIVE_SESSIONS.get(_trace_key(trace))
    if sess is not None:
        try:
            return sess.query(sql)
        except TraceProcessorError:
            pass
    return _tp_qc(trace, sql, tp=Path(tp or TRACE_PROCESSOR))


# 兼容个别已改写为 _q_exec 的调用点。
_q_exec = query_csv
# 热/降频判定阈值（不依赖 PerfDog：信号全部来自本机 atrace "freq" 采到的
# cpufreq/gpufreq counter + GPU Busy + 掉帧率，本机采集即可算）。
FREQ_THROTTLE_RATIO = 0.85  # 频率占峰比 / 后半 vs 前半 低于此值视为「明显偏低」
FREQ_TREND_RATIO = 0.90  # 后半场 / 前半场低于此值视为「越打越卡」
GPU_BUSY_LOAD_MIN = 60.0  # 仍在此 Busy% 以上 = 限频但还满负荷
OVER_BUDGET_LOAD_MIN = 0.20  # 超预算帧占比达到此值 = 确实在掉帧
THERMAL_TEMP_MIN_C = 45.0  # sysfs/dumpsys 峰值温度佐证线（设备相关，仅作佐证）
# perf 采样后业务符号覆盖率下限：低于它说明正式包未配符号（函数退化成地址），
# 无法把热点归因到 C# 方法 → 外壳校验判不通过，提示补 symbols.zip / lib*.sym.so。
SYMBOL_COVERAGE_MIN = 0.5
# Thermal Status 档位（Android PowerManager）：越低越正常，>=3 表示已进入明显降档。
_THERMAL_STATUS_LABELS = {
    0: "NONE",
    1: "LIGHT",
    2: "MODERATE",
    3: "SEVERE",
    4: "CRITICAL",
    5: "EMERGENCY",
    6: "SHUTDOWN",
}


class IngestError(RuntimeError):
    pass


@dataclass(frozen=True)
class FrameWindow:
    ts_ns: int
    dur_ns: int

    @property
    def end_ns(self) -> int:
        return self.ts_ns + self.dur_ns


@dataclass
class ClockContext:
    """Conversions that put Perfetto, simpleperf and Snapdragon on one BOOTTIME axis."""

    realtime_offset_ns: int | None = None
    monotonic_offset_ns: int | None = None
    capture_start_boottime_ns: int = 0
    pc_to_phone_offset_ns: int = 0
    simpleperf_offset_ns: int = 0
    notes: list[str] | None = None

    def realtime_to_boottime(self, ts_ns: int) -> int:
        if self.realtime_offset_ns is None:
            raise IngestError("trace 没有 REALTIME→BOOTTIME 的 clock_snapshot")
        return ts_ns + self.realtime_offset_ns

    def monotonic_to_boottime(self, ts_ns: int) -> int:
        if self.monotonic_offset_ns is None:
            raise IngestError("trace 没有 MONOTONIC→BOOTTIME 的 clock_snapshot")
        return ts_ns + self.monotonic_offset_ns

    def pc_wall_to_boottime(self, pc_wall_ns: int) -> int:
        return self.realtime_to_boottime(pc_wall_ns + self.pc_to_phone_offset_ns)

    def relative_to_boottime(self, relative_ns: int) -> int:
        return self.capture_start_boottime_ns + relative_ns

    def simpleperf_to_boottime(self, ts_ns: int, clockid: str) -> int:
        if clockid == "boottime":
            return ts_ns + self.simpleperf_offset_ns
        if clockid == "monotonic":
            if self.simpleperf_offset_ns:
                return ts_ns + self.simpleperf_offset_ns
            return self.monotonic_to_boottime(ts_ns)
        raise IngestError(f"unsupported simpleperf clockid: {clockid}")


_CLOCK_IDS = {
    1: "REALTIME",
    2: "REALTIME_COARSE",
    3: "MONOTONIC",
    4: "MONOTONIC_COARSE",
    5: "MONOTONIC_RAW",
    6: "BOOTTIME",
    7: "BOOTTIME_RAW",
}



def _metadata(path: Path) -> dict[str, Any]:
    json_path = path / "meta.json"
    yaml_path = path / "meta.yaml"
    if json_path.exists():
        value = json.loads(json_path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise IngestError(f"metadata must be an object: {json_path}")
        return value
    if yaml_path.exists():
        result: dict[str, Any] = {}
        for line in yaml_path.read_text(encoding="utf-8-sig").splitlines():
            match = re.match(r"^([A-Za-z_][\w-]*):\s*(.*?)\s*$", line)
            if match:
                raw = match.group(2).strip().strip("\"'")
                result[match.group(1)] = raw
        return result
    raise IngestError(f"missing meta.json or meta.yaml in {path}")


def _load_manifest(session_dir: Path) -> dict[str, Any]:
    path = Path(session_dir) / "perfetto_manifest.json"
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    return value if isinstance(value, dict) else {}


def _manifest_simpleperf_offset(manifest: dict[str, Any]) -> int:
    for entry in manifest.get("files", []):
        path = str(entry.get("path", "")).lower()
        if "simpleperf" not in path and not path.endswith((".data", ".proto")):
            continue
        try:
            return int((entry.get("clocks") or {}).get("offset_ns", 0) or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def _meta_int(meta: dict[str, Any], *keys: str) -> int:
    for key in keys:
        raw = meta.get(key)
        if raw in (None, ""):
            continue
        try:
            return int(float(str(raw).strip().strip("\"'")))
        except (TypeError, ValueError):
            continue
    return 0


def _parse_clock_rows(rows: list[dict[str, str]]) -> tuple[int | None, int | None]:
    by_ts: dict[str, dict[str, int]] = {}
    for row in rows:
        lower = {k.lower(): v for k, v in row.items()}
        raw_ts = lower.get("ts") or lower.get("timestamp")
        if raw_ts in (None, "", "[NULL]"):
            continue
        name = (lower.get("clock_name") or "").upper()
        if not name:
            try:
                name = _CLOCK_IDS.get(int(float(lower.get("clock_id") or "")), "")
            except (TypeError, ValueError):
                name = ""
        raw_value = lower.get("clock_value") or lower.get("clock_value_ns") or lower.get("value")
        if not name or raw_value in (None, "", "[NULL]"):
            continue
        try:
            by_ts.setdefault(str(int(float(raw_ts))), {})[name] = int(float(raw_value))
        except (TypeError, ValueError):
            continue

    realtime_offsets: list[int] = []
    monotonic_offsets: list[int] = []
    for values in by_ts.values():
        boot = values.get("BOOTTIME") or values.get("BOOTTIME_RAW")
        realtime = values.get("REALTIME") or values.get("REALTIME_COARSE")
        monotonic = values.get("MONOTONIC") or values.get("MONOTONIC_RAW")
        if boot is not None and realtime is not None:
            realtime_offsets.append(boot - realtime)
        if boot is not None and monotonic is not None:
            monotonic_offsets.append(boot - monotonic)
    realtime_offset = int(statistics.median(realtime_offsets)) if realtime_offsets else None
    monotonic_offset = int(statistics.median(monotonic_offsets)) if monotonic_offsets else None
    return realtime_offset, monotonic_offset


def _read_clock_snapshot(trace: Path, *, tp: Path) -> tuple[int | None, int | None]:
    for sql in (
        "SELECT ts, clock_name, clock_value FROM clock_snapshot ORDER BY ts",
        "SELECT ts, clock_id, clock_value FROM clock_snapshot ORDER BY ts",
        "SELECT * FROM clock_snapshot ORDER BY ts LIMIT 500",
    ):
        try:
            rows = _q_exec(trace, sql, tp=tp)
        except TraceProcessorError:
            continue
        realtime, monotonic = _parse_clock_rows(rows)
        if realtime is not None or monotonic is not None:
            return realtime, monotonic
    return None, None


def _trace_start_boottime(trace: Path, *, tp: Path) -> int:
    for sql in (
        "SELECT MIN(ts) AS ts FROM slice",
        "SELECT MIN(ts) AS ts FROM sched",
        "SELECT MIN(ts) AS ts FROM clock_snapshot",
    ):
        try:
            rows = _q_exec(trace, sql, tp=tp)
        except TraceProcessorError:
            continue
        if rows and rows[0].get("ts") not in (None, "", "[NULL]"):
            try:
                return int(float(rows[0]["ts"]))
            except (TypeError, ValueError):
                continue
    return 0


def _auto_pc_offset(meta: dict[str, Any], capture_start_boottime_ns: int) -> tuple[int, str | None]:
    explicit = _meta_int(meta, "pc_to_phone_offset_ns", "pc_clock_offset_ns", "pc_offset_ns")
    if explicit:
        return explicit, None
    started = str(meta.get("started_local", "")).strip()
    if not started or capture_start_boottime_ns <= 0:
        return 0, None
    try:
        pc_start_ns = int(datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp() * 1_000_000_000)
    except ValueError:
        return 0, None
    offset = capture_start_boottime_ns - pc_start_ns
    return offset, (
        f"未提供 pc_to_phone_offset_ns，用 started_local 与 trace 起点自动估算 "
        f"{offset}ns；Snapdragon 绝对时间对齐建议复核"
    )


def _build_clock_context(
    session_dir: Path,
    trace: Path,
    meta: dict[str, Any],
    *,
    tp: Path,
) -> ClockContext:
    notes: list[str] = []
    manifest = _load_manifest(session_dir)
    realtime_offset, monotonic_offset = _read_clock_snapshot(trace, tp=tp)
    if realtime_offset is None:
        notes.append("Perfetto trace 没有可解析的 REALTIME clock_snapshot，Snapdragon PC 时间无法精确对齐")
    if monotonic_offset is None:
        notes.append("Perfetto trace 没有可解析的 MONOTONIC clock_snapshot，simpleperf 默认时钟无法换算")
    if manifest:
        trace_clock = str((manifest.get("trace_time") or {}).get("clock", "")).upper()
        if trace_clock and trace_clock != "BOOTTIME":
            notes.append(f"perfetto_manifest trace_time={trace_clock}，不是 BOOTTIME")
        machines = {
            str((entry.get("machine") or {}).get("name", ""))
            for entry in manifest.get("files", [])
            if (entry.get("machine") or {}).get("name")
        }
        if len(machines) > 1:
            notes.append(f"perfetto_manifest 中存在多台 machine: {sorted(machines)}")
        offset = _manifest_simpleperf_offset(manifest)
        if offset and monotonic_offset is not None and abs(offset - monotonic_offset) > 1_000_000:
            notes.append(
                f"perfetto_manifest simpleperf offset={offset} 与 clock_snapshot "
                f"MONOTONIC→BOOTTIME={monotonic_offset} 相差超过 1ms，请复核"
            )
    capture_start = _trace_start_boottime(trace, tp=tp)
    pc_offset, pc_note = _auto_pc_offset(meta, capture_start)
    if pc_note:
        notes.append(pc_note)
    return ClockContext(
        realtime_offset_ns=realtime_offset,
        monotonic_offset_ns=monotonic_offset,
        capture_start_boottime_ns=capture_start,
        pc_to_phone_offset_ns=pc_offset,
        simpleperf_offset_ns=_manifest_simpleperf_offset(manifest),
        notes=notes,
    )


def _single(rows: list[dict[str, str]], key: str) -> float:
    if not rows or rows[0].get(key) in (None, "", "[NULL]"):
        return 0.0
    try:
        return float(rows[0][key])
    except (TypeError, ValueError):
        return 0.0


def _q(package: str) -> str:
    return package.replace("'", "''")


def _windows(rows: list[dict[str, str]]) -> list[FrameWindow]:
    out: list[FrameWindow] = []
    for row in rows:
        try:
            ts = int(float(row["ts_ns"]))
            dur = int(float(row["dur_ns"]))
        except (KeyError, TypeError, ValueError):
            continue
        if dur > 0:
            out.append(FrameWindow(ts_ns=ts, dur_ns=dur))
    return out


def _build_sym_dirs(extra: Path | None = None) -> list[str]:
    """收集可供 Trace Processor bundle / 符号化的 so 目录。

    - PERF_AGENT_UNITY_BUILD_CACHE（Bee Android artifacts）
    - 会话 symbols/ 或 PERF_AGENT_SYMBOLS_ZIP 解压后的 .symbols_cache（含 arm64-v8a/*.sym.so）
    """
    dirs: list[str] = []
    seen: set[str] = set()

    def _add(path: Path) -> None:
        if not path.is_dir():
            return
        key = str(path.resolve())
        if key in seen:
            return
        seen.add(key)
        dirs.append(key)

    if UNITY_BUILD_CACHE is not None:
        for rel in ("il2cppOutput/build/arm64-v8a", "libunity/arm64-v8a"):
            _add(UNITY_BUILD_CACHE / rel)
    if extra is not None and extra.exists():
        _add(extra)
        arm = extra / "arm64-v8a"
        _add(arm)
        try:
            for child in extra.iterdir():
                if child.is_dir() and (
                    (child / "libil2cpp.sym.so").exists()
                    or any(child.glob("*.sym.so"))
                    or any(child.glob("libil2cpp*.so"))
                ):
                    _add(child)
        except OSError:
            pass
    return dirs


def _bundle_inputs_mtime(trace: Path, symbol_dir: Path | None) -> float:
    """Latest mtime among perf.data + symbol tree (so Build ID swaps rebuild bundle)."""
    latest = trace.stat().st_mtime if trace.is_file() else 0.0
    if symbol_dir is None or not Path(symbol_dir).exists():
        return latest
    root = Path(symbol_dir)
    marker = root / ".build_id"
    for path in (root, marker):
        try:
            if path.exists():
                latest = max(latest, path.stat().st_mtime)
        except OSError:
            pass
    try:
        for path in root.rglob("libil2cpp*"):
            try:
                latest = max(latest, path.stat().st_mtime)
            except OSError:
                continue
    except OSError:
        pass
    return latest


def _ensure_symbolized(trace: Path, tp: Path, *, symbol_dir: Path | None = None) -> Path:
    """把 perf.data 符号化成 perf.bundle.tar；失败退回原 trace。"""
    if trace.name != "perf.data":
        return trace
    bundle = trace.with_name("perf.bundle.tar")
    inputs_mtime = _bundle_inputs_mtime(trace, symbol_dir)
    if bundle.exists() and bundle.stat().st_mtime >= inputs_mtime:
        return bundle
    dirs = _build_sym_dirs(symbol_dir)
    if not dirs:
        return trace
    if bundle.exists():
        try:
            bundle.unlink()
        except OSError:
            pass
    env = os.environ.copy()
    if LLVM_BIN is not None and LLVM_BIN.exists():
        env["PATH"] = str(LLVM_BIN) + os.pathsep + env.get("PATH", "")
    try:
        proc = subprocess.run(
            [str(tp), "bundle", "--symbol-paths", ",".join(dirs), str(trace), str(bundle)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return trace
    if proc.returncode == 0 and bundle.exists():
        return bundle
    return trace


def _game_upid(trace: Path, package: str, tp: Path) -> int:
    """Resolve the game's upid.

    Prefers an exact process-name match. Release Android builds are not profileable, so the
    process_stats name can be missing/truncated; fall back to locating the UnityMain / gfx
    worker thread, which is always emitted by process_stats.
    """
    rows = query_csv(
        trace,
        f"SELECT upid FROM process WHERE name = '{_q(package)}' LIMIT 1",
        tp=tp,
    )
    if rows and rows[0].get("upid") not in (None, "", "[NULL]", "NULL"):
        return int(float(rows[0]["upid"]))
    rows = query_csv(
        trace,
        """
        SELECT upid FROM thread
        WHERE name IN ('UnityMain', 'UnityGfxDeviceWorker', 'UnityGfxDeviceW', 'UnityGfxDevice')
          AND upid IS NOT NULL
        ORDER BY utid LIMIT 1
        """,
        tp=tp,
    )
    if rows and rows[0].get("upid") not in (None, "", "[NULL]", "NULL"):
        return int(float(rows[0]["upid"]))
    return -1


def _unity_thread_count(trace: Path, package: str, tp: Path) -> int:
    upid = _game_upid(trace, package, tp)
    if upid < 0:
        return 0
    thread_rows = query_csv(
        trace,
        f"""
        SELECT COUNT(DISTINCT t.utid) AS n
        FROM thread t
        WHERE t.upid = {upid}
          AND (t.name LIKE 'Unity%' OR t.name LIKE 'Gfx%' OR t.name = 'Main Thread')
        """,
        tp=tp,
    )
    return int(_single(thread_rows, "n"))


def _thread_role_counts(trace: Path, package: str, tp: Path) -> dict[str, int]:
    """游戏进程内线程按角色归一的计数（A8：跨采集只能比角色，`utid` 出了这份 trace 就作废）。

    `Job.Worker 3` 与 `Job.Worker 5` 是同一个角色；把它们当成两个线程再去跨局比，
    结果必然是「线程全变了」。
    """
    upid = _game_upid(trace, package, tp)
    if upid < 0:
        return {}
    try:
        rows = query_csv(
            trace,
            f"""
            SELECT t.name AS name, COUNT(*) AS n
            FROM thread t
            WHERE t.upid = {upid}
            GROUP BY t.name
            """,
            tp=tp,
        )
    except TraceProcessorError:
        return {}
    counts: dict[str, int] = {}
    for row in rows:
        role = thread_role(str(row.get("name") or ""))
        try:
            n = int(float(row.get("n") or 0))
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            counts[role] = counts.get(role, 0) + n
    return counts


def _segments_from_fs_seg(
    trace: Path, *, tp: Path, capture_end_ns: int = 0
) -> list[dict[str, Any]]:
    """把 `fs.seg` 计数器展开成段区间，并给出「段名#出现次序」身份键（A8）。

    `fs.seg` 是阶跃计数器：某个值持续有效直到下一次写入。旧实现只取最后一个值，
    于是「一局里 boss_ult 出现两次」被压成一段，跨采集对比也无从区分第一次和第二次。
    """
    if _has_session(trace):
        # 读 fs_segment 固定口径视图（段区间 + 出现次序），口径与原始表展开一致。
        try:
            rows = query_csv(
                trace,
                "SELECT start_ns, end_ns, seg_id, occurrence FROM fs_segment ORDER BY start_ns",
                tp=tp,
            )
        except TraceProcessorError:
            return []
        seg_out: list[dict[str, Any]] = []
        for row in rows:
            try:
                start_ns = int(float(row["start_ns"]))
                seg_id = int(float(row["seg_id"]))
                occurrence = int(float(row["occurrence"]))
            except (KeyError, TypeError, ValueError):
                continue
            end_raw = row.get("end_ns")
            end_ns = (
                int(float(end_raw))
                if end_raw not in (None, "", "NULL", "[NULL]")
                else capture_end_ns
            )
            name = FS_SEGMENT_NAMES.get(seg_id, f"seg{seg_id}")
            seg_out.append(
                {
                    "name": name,
                    "seg_id": seg_id,
                    "occurrence": occurrence,
                    "key": segment_key(name, occurrence),
                    "start_ns": start_ns,
                    "end_ns": end_ns,
                }
            )
        return seg_out
    try:
        rows = query_csv(
            trace,
            """
            SELECT c.ts AS ts, c.value AS seg
            FROM counter c JOIN counter_track ct ON c.track_id = ct.id
            WHERE ct.name = 'fs.seg' ORDER BY c.ts
            """,
            tp=tp,
        )
    except TraceProcessorError:
        return []
    steps: list[tuple[int, int]] = []
    for row in rows:
        try:
            ts = int(float(row["ts"]))
            value = int(float(row["seg"]))
        except (KeyError, TypeError, ValueError):
            continue
        if steps and steps[-1][1] == value:
            continue
        steps.append((ts, value))
    segments: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for i, (ts, value) in enumerate(steps):
        name = FS_SEGMENT_NAMES.get(value, f"seg{value}")
        occurrence = seen.get(name, 0) + 1
        seen[name] = occurrence
        end_ns = steps[i + 1][0] if i + 1 < len(steps) else capture_end_ns
        segments.append(
            {
                "name": name,
                "seg_id": value,
                "occurrence": occurrence,
                "key": segment_key(name, occurrence),
                "start_ns": ts,
                "end_ns": end_ns,
            }
        )
    return segments


def _fill_segment_stats(
    segments: list[dict[str, Any]], frames: list[FrameWindow], *, budget_ms: float
) -> list[dict[str, Any]]:
    """帧只在所属段内统计：段级分布才是可跨采集比的东西（A8「帧不直接对帧」）。"""
    if not segments:
        return segments
    out: list[dict[str, Any]] = []
    for seg in segments:
        start = int(seg.get("start_ns") or 0)
        end = int(seg.get("end_ns") or 0)
        durs = [
            f.dur_ns / 1_000_000
            for f in frames
            if f.dur_ns > 0 and f.ts_ns >= start and (end <= start or f.ts_ns < end)
        ]
        record = dict(seg)
        record["frames"] = len(durs)
        record["over_budget_frames"] = sum(1 for v in durs if v > budget_ms)
        record["over_budget_ratio"] = (
            record["over_budget_frames"] / len(durs) if durs else 0.0
        )
        record["mean_frame_ms"] = sum(durs) / len(durs) if durs else 0.0
        out.append(record)
    return out


def _counter_stats(trace: Path, prefix: str, *, tp: Path) -> dict[str, dict[str, float]]:
    if prefix == "fs." and _has_session(trace):
        # 读 fs_counter 固定口径视图（全部 fs.* 计数器采样），口径与原始表一致。
        rows = query_csv(
            trace,
            """
            SELECT name AS name,
                   COUNT(*) AS n,
                   AVG(value) AS avg_value,
                   MIN(value) AS min_value,
                   MAX(value) AS max_value
            FROM fs_counter
            GROUP BY name
            """,
            tp=tp,
        )
    else:
        rows = query_csv(
            trace,
            f"""
            SELECT ct.name AS name,
                   COUNT(*) AS n,
                   AVG(c.value) AS avg_value,
                   MIN(c.value) AS min_value,
                   MAX(c.value) AS max_value
            FROM counter c
            JOIN counter_track ct ON c.track_id = ct.id
            WHERE ct.name LIKE '{prefix}%'
            GROUP BY ct.name
            """,
            tp=tp,
        )
    out: dict[str, dict[str, float]] = {}
    for row in rows:
        name = row.get("name") or ""
        if not name:
            continue
        out[name] = {
            "n": _single([row], "n"),
            "avg": _single([row], "avg_value"),
            "min": _single([row], "min_value"),
            "max": _single([row], "max_value"),
        }
    return out


def _get_fs_frames(trace: Path, *, tp: Path) -> tuple[list[FrameWindow], dict[str, dict[str, float]]]:
    """Prefer FsProbe fs.frame counter ticks: they survive release IL2CPP builds."""
    if _has_session(trace):
        try:
            rows = query_csv(
                trace,
                "SELECT frame_seq, ts_ns, dur_ns FROM fs_frame_window ORDER BY ts_ns",
                tp=tp,
            )
        except TraceProcessorError:
            rows = []
        parsed: list[tuple[int, int | None]] = []  # (ts_ns, dur_ns or None)
        parsed_durs: list[int] = []
        for row in rows:
            try:
                ts = int(float(row["ts_ns"]))
            except (KeyError, TypeError, ValueError):
                continue
            dur_raw = row.get("dur_ns")
            dur = (
                int(float(dur_raw))
                if dur_raw not in (None, "", "NULL", "[NULL]")
                else None
            )
            parsed.append((ts, dur))
            if dur is not None and dur > 0:
                parsed_durs.append(dur)
        median_interval = int(statistics.median(parsed_durs)) if parsed_durs else 0
        frames: list[FrameWindow] = []
        for ts, dur in parsed:
            d = dur if dur is not None and dur > 0 else median_interval
            if d > 0:
                frames.append(FrameWindow(ts_ns=ts, dur_ns=d))
        return frames, _counter_stats(trace, "fs.", tp=tp)

    # 原始表路径（无 warm session）：fs.frame counter ticks，遇到 NULL end 时退化成中位数间隔。
    rows = query_csv(
        trace,
        """
        WITH f AS (
          SELECT c.ts AS ts, c.value AS frame
          FROM counter c
          JOIN counter_track ct ON c.track_id = ct.id
          WHERE ct.name = 'fs.frame'
          ORDER BY c.ts
        )
        SELECT ts, frame, LEAD(ts) OVER (ORDER BY ts) AS next_ts
        FROM f
        """,
        tp=tp,
    )
    if not rows:
        return [], {}
    parsed: list[tuple[int, int, int | None]] = []
    for row in rows:
        try:
            ts = int(float(row["ts"]))
        except (KeyError, TypeError, ValueError):
            continue
        next_raw = row.get("next_ts")
        try:
            next_ts = int(float(next_raw)) if next_raw not in (None, "", "NULL", "[NULL]") else None
        except (TypeError, ValueError):
            next_ts = None
        parsed.append((ts, len(parsed) + 1, next_ts))
    intervals = [nxt - ts for ts, _frame, nxt in parsed if nxt is not None and nxt > ts]
    median_interval = int(statistics.median(intervals)) if intervals else 0
    frames: list[FrameWindow] = []
    for ts, _frame, nxt in parsed:
        dur = (nxt - ts) if nxt is not None and nxt > ts else median_interval
        if dur > 0:
            frames.append(FrameWindow(ts_ns=ts, dur_ns=dur))
    return frames, _counter_stats(trace, "fs.", tp=tp)


def _fs_probe_offset(default: int = 1) -> tuple[int, str]:
    """A7 校准偏移：从 configs/project.yaml 的 fs_probe.frame_stat_offset_frames 读取。

    这是「LateUpdate 渲染统计相对逻辑帧滞后几帧」的实测值，由 fs_calibrate 测量后回填。
    """
    path = CONFIGS / "project.yaml"
    if not path.exists():
        return default, "default"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return default, "default"
    for line in text.splitlines():
        match = re.match(r"^\s*frame_stat_offset_frames:\s*(-?\d+)", line)
        if match:
            return max(0, int(match.group(1))), path.name
    return default, "default"


def _fs_counter_series(trace: Path, names: list[str], *, tp: Path) -> list[tuple[int, dict[str, float]]]:
    """把若干 fs.* 计数器轨按 ts 合并成 [(ts, {name: value}), ...]，供逐帧对齐使用。"""
    if not names:
        return []
    placeholders = ",".join(f"'{n}'" for n in names)
    try:
        if _has_session(trace):
            rows = query_csv(
                trace,
                f"""
                SELECT ts_ns AS ts, name, value
                FROM fs_counter
                WHERE name IN ({placeholders})
                ORDER BY ts_ns
                """,
                tp=tp,
            )
        else:
            rows = query_csv(
                trace,
                f"""
                SELECT c.ts AS ts, ct.name AS name, c.value AS value
                FROM counter c
                JOIN counter_track ct ON c.track_id = ct.id
                WHERE ct.name IN ({placeholders})
                ORDER BY c.ts
                """,
                tp=tp,
            )
    except TraceProcessorError:
        return []
    merged: dict[int, dict[str, float]] = {}
    for row in rows:
        try:
            ts = int(float(row["ts"]))
            value = float(row["value"])
        except (KeyError, TypeError, ValueError):
            continue
        name = str(row.get("name") or "")
        if name:
            merged.setdefault(ts, {})[name] = value
    return [(ts, merged[ts]) for ts in sorted(merged)]


def _fs_render_stats_aligned(
    trace: Path,
    frames: list[FrameWindow],
    offset_frames: int,
    *,
    tp: Path,
) -> list[dict[str, float] | None]:
    """A7 校准：把每根 fs.dc/fs.setpass/fs.particles 样本对齐到它「描述」的逻辑帧。

    渲染统计在第 (i+offset) 帧窗口内被读到，却描述第 i 帧的渲染——因此对逻辑帧 i，
    取落在 frames[i+offset] 时间窗内的样本。返回 aligned[i]=该帧的 {dc,setpass,particles}。
    """
    series = _fs_counter_series(trace, ["fs.dc", "fs.setpass", "fs.particles"], tp=tp)
    if not series:
        return []
    # 关键：atrace 每个 counter 是独立事件、时间戳不完全相同，不能按「完全相等的 ts」合并，
    # 否则每个采样点只含某一个 counter。这里按轨拆开，各自在窗口内取最近的样本。
    per_name: dict[str, list[tuple[int, float]]] = {}
    for ts, sample in series:
        for name, value in sample.items():
            per_name.setdefault(name, []).append((ts, value))
    aligned: list[dict[str, float] | None] = [None] * len(frames)
    for i, _frame in enumerate(frames):
        j = i + offset_frames
        if j < 0 or j >= len(frames):
            continue
        window = frames[j]
        merged: dict[str, float] = {}
        for name, points in per_name.items():
            starts = [p[0] for p in points]
            k = bisect_left(starts, window.ts_ns)
            if k < len(points) and points[k][0] < window.end_ns:
                merged[name] = points[k][1]
        if merged:
            aligned[i] = merged
    return aligned


def _on_time_flag(value: Any) -> bool | None:
    if value in (None, "", "NULL", "[NULL]"):
        return None
    text = str(value).strip().lower()
    if text in ("1", "true"):
        return True
    if text in ("0", "false"):
        return False
    return None


def _opt_int(value: Any) -> int | None:
    if value in (None, "", "NULL", "[NULL]"):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _fs_token_by_frame(trace: Path, *, tp: Path) -> dict[int, int]:
    """B：游戏上报的 (应用帧 fs.frame → 显示侧 token) 配对。

    FsProbe 每次绑定新显示时间线时写两个计数器：
    `fs.frame_token`(= Android AChoreographer preferred vsyncId，与 Perfetto
    surface_frame_token 同源) 与 `fs.frame_token_for`(=它属于哪个 fs.frame)。
    Unity FrameTimingManager 只有时间戳、没有可 JOIN 的 token。
    优先读 A10 表层 `fs_frame_window.frame_token`（同口径）；无 warm session 时再走原始计数器
    按写入顺序配成 dict[应用帧] = token —— 因此 token 的 present 延迟不会导致错位。
    """
    if _has_session(trace):
        try:
            rows = query_csv(
                trace,
                """
                SELECT reported_frame, frame_token
                FROM fs_frame_window
                WHERE frame_token IS NOT NULL
                """,
                tp=tp,
            )
        except TraceProcessorError:
            rows = []
        out: dict[int, int] = {}
        for row in rows:
            try:
                reported = int(float(row["reported_frame"]))
                token = int(float(row["frame_token"]))
            except (KeyError, TypeError, ValueError):
                continue
            if reported > 0 and token > 0:
                out[reported] = token
        if out:
            return out
    try:
        rows = query_csv(
            trace,
            """
            SELECT c.ts AS ts, ct.name AS name, c.value AS value
            FROM counter c JOIN counter_track ct ON c.track_id = ct.id
            WHERE ct.name IN ('fs.frame_token', 'fs.frame_token_for')
            ORDER BY c.ts
            """,
            tp=tp,
        )
    except TraceProcessorError:
        return {}
    cur_token: int | None = None
    out = {}
    for row in rows:
        name = str(row.get("name") or "")
        try:
            val = int(float(row["value"]))
        except (KeyError, TypeError, ValueError):
            continue
        if name == "fs.frame_token":
            cur_token = val
        elif name == "fs.frame_token_for" and cur_token and val > 0:
            out[val] = cur_token
            # 用掉即清空：防止同一个 token 被误绑到多个应用帧（例如出现连续
            # 两个 fs.frame_token_for 却没有新的 fs.frame_token 时）。
            cur_token = None
    return out


def _display_info_by_token(
    trace: Path, *, tp: Path
) -> tuple[dict[int, dict[str, Any]], str]:
    """B：系统 FrameTimeline 表建 token → 显示侧信息（on_time/jank/present_type）。

    按 display_frame_token / surface_frame_token 两列都做键，命中任一即可。
    """
    try:
        rows = query_csv(
            trace,
            """
            SELECT display_frame_token AS dft, surface_frame_token AS sft,
                   present_type AS present_type, on_time_finish AS on_time,
                   jank_type AS jank_type
            FROM actual_frame_timeline_slice
            ORDER BY ts
            """,
            tp=tp,
        )
    except TraceProcessorError:
        return {}, "unavailable"
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        on_time = _on_time_flag(row.get("on_time"))
        jank_type = str(row.get("jank_type") or "").strip().lower()
        info: dict[str, Any] = {
            "on_time": on_time,
            "jank": bool(
                (on_time is False)
                or (jank_type not in ("", "0", "none", "no jank", "no_jank"))
            ),
            "present_type": _opt_int(row.get("present_type")),
        }
        for col in ("dft", "sft"):
            token = _opt_int(row.get(col))
            if token:
                out[token] = info
    return out, "actual_frame_timeline_slice"


def _get_trace_frames(trace: Path, package: str, tp: Path) -> tuple[list[FrameWindow], int, str, dict]:
    """帧窗口来源顺序按参考文档 A9：Unity PlayerLoop → FsProbe fs.frame → FrameTimeline。

    文档定义的应用帧是「第 N 次 PlayerLoop → 第 N+1 次 PlayerLoop，左闭右开」；
    fs.frame 是游戏自报帧号（A7，用于对齐）；FrameTimeline 是显示侧，最后兜底。
    """
    fs_stats = _counter_stats(trace, "fs.", tp=tp)
    loop_rows = query_csv(
        trace,
        """
        SELECT s.ts AS ts_ns, s.dur AS dur_ns
        FROM slice s
        JOIN thread_track tt ON s.track_id = tt.id
        JOIN thread t ON tt.utid = t.utid
        WHERE t.name = 'UnityMain' AND s.name LIKE 'PlayerLoop%' AND s.dur > 0
        ORDER BY s.ts
        """,
        tp=tp,
    )
    frames = _windows(loop_rows)
    if len(frames) >= 30:
        return frames, _unity_thread_count(trace, package, tp), "unity_playerloop", fs_stats

    fs_frames, _ = _get_fs_frames(trace, tp=tp)
    if len(fs_frames) >= 30:
        return fs_frames, _unity_thread_count(trace, package, tp), "fs.frame", fs_stats

    frame_rows = query_csv(
        trace,
        f"""
        SELECT a.ts AS ts_ns, a.dur AS dur_ns
        FROM actual_frame_timeline_slice a
        WHERE a.upid = {_game_upid(trace, package, tp)} AND a.dur > 0
        ORDER BY a.ts
        """,
        tp=tp,
    )
    frames = _windows(frame_rows)
    return frames, _unity_thread_count(trace, package, tp), "game_frametimeline", fs_stats



def _slice_ratio(
    trace: Path,
    thread_name: str,
    pattern: str,
    *,
    tp: Path,
    start_ns: int = 0,
    end_ns: int = 0,
) -> float:
    """某线程下命中 pattern 的 slice 时长占「窗口墙钟时间」的比例（0~1）。

    分母必须是墙钟时间，否则嵌套 slice 会把分子分母重复累计，比例失真。
    """
    if end_ns > start_ns:
        span_ns = end_ns - start_ns
        window = f" AND s.ts >= {start_ns} AND s.ts < {end_ns}"
    else:
        rows = query_csv(trace, "SELECT MIN(ts) AS mn, MAX(ts + dur) AS mx FROM slice", tp=tp)
        if not rows:
            return 0.0
        try:
            span_ns = int(float(rows[0]["mx"])) - int(float(rows[0]["mn"]))
        except (TypeError, ValueError):
            return 0.0
        window = ""
    rows = query_csv(
        trace,
        f"""
        SELECT SUM(CASE WHEN s.name LIKE '{pattern}' THEN s.dur ELSE 0 END) AS hit_ns
        FROM slice s
        JOIN thread_track tt ON s.track_id = tt.id
        JOIN thread t ON tt.utid = t.utid
        WHERE t.name LIKE '{thread_name}' AND s.dur > 0{window}
        """,
        tp=tp,
    )
    hit = _single(rows, "hit_ns")
    return min(1.0, hit / span_ns) if span_ns > 0 else 0.0


def _runnable_ratio(
    trace: Path,
    thread_name: str,
    *,
    tp: Path,
    start_ns: int = 0,
    end_ns: int = 0,
) -> float:
    """某线程在窗口内处于「可运行但没被调度」(R/R+) 的比例，分母为墙钟时间。

    这样「被抢占/排队」不会被当成阻塞（等待），方便分调度问题 vs 等待问题。
    """
    if end_ns > start_ns:
        span_ns = end_ns - start_ns
        window = f" AND ts.ts >= {start_ns} AND ts.ts < {end_ns}"
    else:
        rows = query_csv(trace, "SELECT MIN(ts) AS mn, MAX(ts + dur) AS mx FROM thread_state", tp=tp)
        if not rows:
            return 0.0
        try:
            span_ns = int(float(rows[0]["mx"])) - int(float(rows[0]["mn"]))
        except (TypeError, ValueError):
            return 0.0
        window = ""
    rows = query_csv(
        trace,
        f"""
        SELECT SUM(CASE WHEN ts.state IN ('R','R+') THEN ts.dur ELSE 0 END) AS runnable_ns
        FROM thread_state ts
        JOIN thread t USING (utid)
        WHERE t.name LIKE '{thread_name}' AND ts.dur > 0{window}
        """,
        tp=tp,
    )
    runnable = _single(rows, "runnable_ns")
    return min(1.0, runnable / span_ns) if span_ns > 0 else 0.0



def _freq_counter_stats(
    trace: Path,
    track_pattern: str,
    *,
    tp: Path,
    start_ns: int = 0,
    end_ns: int = 0,
) -> dict[str, float]:
    """把匹配 track_pattern 的计数器按秒聚合，返回峰值、中位数、占峰比与上下半场比例。

    行为：取每个 counter_track 在每秒内的最大值，再对秒级序列做中位数/峰值。
    可用于判断频率是否被热/功率限制（第二半场频率显著低于第一半场）。
    """
    where = f" AND c.ts >= {start_ns} AND c.ts < {end_ns}" if end_ns > start_ns else ""
    rows = query_csv(
        trace,
        f"""
        SELECT ct.name AS name,
               CAST(c.ts / 1e9 AS INT) AS sec,
               MAX(CAST(c.value AS REAL)) AS max_v,
               AVG(CAST(c.value AS REAL)) AS avg_v
        FROM counter c
        JOIN counter_track ct ON c.track_id = ct.id
        WHERE ct.name LIKE '{track_pattern}'{where}
        GROUP BY ct.name, sec
        ORDER BY sec
        """,
        tp=tp,
    )
    if not rows:
        return {}
    by_name: dict[str, list[tuple[int, float]]] = {}
    for r in rows:
        try:
            sec = int(float(r["sec"]))
            max_v = float(r["max_v"])
        except (TypeError, ValueError):
            continue
        by_name.setdefault(str(r["name"]), []).append((sec, max_v))

    stats: dict[str, float] = {}
    for name, points in by_name.items():
        points.sort()
        maxes = [v for _, v in points]
        peak = max(maxes)
        p50 = sorted(maxes)[len(maxes) // 2]
        ratio = p50 / peak if peak else 1.0
        mid_sec = points[len(points) // 2][0]
        first = [v for sec, v in points if sec <= mid_sec]
        second = [v for sec, v in points if sec > mid_sec]
        half_ratio = (sum(second) / len(second)) / (sum(first) / len(first)) if first and second else 1.0
        stats[f"{name}_peak"] = peak
        stats[f"{name}_p50"] = p50
        stats[f"{name}_ratio"] = ratio
        stats[f"{name}_half_ratio"] = half_ratio
    return stats


def _counter_avg(
    trace: Path,
    track_name: str,
    *,
    tp: Path,
    start_ns: int = 0,
    end_ns: int = 0,
) -> float:
    window = ""
    if end_ns > start_ns:
        window = f" AND c.ts >= {start_ns} AND c.ts < {end_ns}"
    rows = query_csv(
        trace,
        f"""
        SELECT AVG(c.value) AS avg_value
        FROM counter c JOIN counter_track ct ON c.track_id = ct.id
        WHERE ct.name LIKE '%{track_name}%'{window}
        """,
        tp=tp,
    )
    return _single(rows, "avg_value")


def _overlap_ns(
    start_ns: int,
    end_ns: int,
    intervals: list[tuple[int, int]],
    starts: list[int],
) -> int:
    """Overlap of [start_ns, end_ns) with a start-sorted, non-overlapping interval list."""
    if not intervals or end_ns <= start_ns:
        return 0
    idx = max(bisect_left(starts, start_ns) - 1, 0)
    total = 0
    while idx < len(intervals):
        begin, finish = intervals[idx]
        if begin >= end_ns:
            break
        lo = begin if begin > start_ns else start_ns
        hi = finish if finish < end_ns else end_ns
        if hi > lo:
            total += hi - lo
        idx += 1
    return total


# 主线程等待区间的「等 GPU/呈现」判别关键字：看 blocked_function 与唤醒线程名。
# 没有 Gfx.WaitForPresent marker 的 release 包里，waker 是唯一还活着的信号。
GPU_WAIT_HINTS = (
    "unitygfx",
    "renderthread",
    "surfaceflinger",
    "hwui",
    "gpu",
    "fence",
    "present",
    "vsync",
)

# 这份 trace 的 state 词表是混合的：既有 TP 归一化的 Running/Runnable/Sleeping，
# 也有 sched 原始的 R/R+/S/D/I。只有 S/D/I 才算"在等"；R/R+ 是"可运行但没被调度"，
# 它们的 waker 必然为空，混进等待会同时虚增等待占比、污染唤醒源分布。
_RUNNING_STATES = frozenset({"Running", "R"})
_RUNNABLE_STATES = frozenset({"Runnable", "R+"})
_BLOCKED_STATES = frozenset({"S", "D", "I", "Sleeping", "Uninterruptible Sleep"})


def _unity_main_utid(trace: Path, tp: Path) -> int | None:
    """选真正在跑的 UnityMain。

    Unity 采集里经常有一个同名停驻线程（整段采集只有一条多秒级睡眠），
    按名字匹配会把它的睡眠在每一帧里重复计一遍。
    """
    try:
        rows = query_csv(
            trace,
            """
            SELECT t.utid AS utid,
                   SUM(CASE WHEN ts.state IN ('Running', 'R') THEN ts.dur ELSE 0 END) AS run_ns
            FROM thread t
            JOIN thread_state ts ON ts.utid = t.utid
            WHERE t.name = 'UnityMain'
            GROUP BY t.utid
            ORDER BY run_ns DESC
            """,
            tp=tp,
        )
    except TraceProcessorError:
        return None
    for row in rows:
        try:
            return int(float(row["utid"]))
        except (KeyError, TypeError, ValueError):
            continue
    return None


def _long_frame_main_thread_wait(
    trace: Path,
    frames: list[FrameWindow],
    *,
    budget_ms: float,
    tp: Path,
) -> dict[str, Any]:
    """长帧（参考文档 A11：frame_ms > budget_ms）里主线程到底在等什么。

    文档没有「中位帧动态门限」这类口径：长帧就是超预算帧，阈值 = 项目帧预算。

        wait_ratio        = Σ(长帧窗口内 UnityMain 处于 S/D/I) / Σ(长帧时长)
        runnable_ratio    = 其中「可运行但没被调度」(R/R+) 的占比
        wait_present_ratio= 长帧内落在呈现链路（swappy queuePresent / waitUntil，
                            或 Gfx.WaitForPresent）的占比
        wait_gpu_ratio    = 其中 blocked_function / 唤醒线程指向 GPU·呈现的部分

    release 包里 Unity 引擎 marker 会被 strip，但 swappy（Android Frame Pacing）那条
    present/pacing 路径还在，是长帧归因的主要证据；waker 在部分采集里为 NULL，
    因此 present 覆盖率优先于 wait_gpu_ratio 使用。
    """
    frame_ms = [f.dur_ns / 1_000_000 for f in frames]
    result: dict[str, Any] = {
        "threshold_ms": budget_ms,
        "long_frames": 0,
        "total_frames": len(frames),
        "wait_ratio": 0.0,
        "wait_present_ratio": 0.0,
        "wait_gpu_ratio": 0.0,
        "wait_gpu_known": True,
        "runnable_ratio": 0.0,
        "present_ratio_normal": 0.0,
        "unity_main_utid": 0,
        "states": {},
        "blocked": {},
        "wakers": {},
        "waker_roles": {},
    }
    if not frame_ms:
        return result
    threshold_ms = budget_ms
    long_frames = [f for f in frames if f.dur_ns > threshold_ms * 1_000_000]
    normal_frames = [f for f in frames if f.dur_ns <= threshold_ms * 1_000_000]
    result["threshold_ms"] = threshold_ms
    result["long_frames"] = len(long_frames)
    if not long_frames:
        return result

    start_ns = min(f.ts_ns for f in long_frames)
    end_ns = max(f.end_ns for f in long_frames)
    window = f"ts.ts < {end_ns} AND ts.ts + ts.dur > {start_ns}"
    utid = _unity_main_utid(trace, tp)
    result["unity_main_utid"] = utid or 0
    state_filter = f"ts.utid = {utid}" if utid is not None else "t.name LIKE 'UnityMain'"
    state_rows: list[dict[str, str]] = []
    for sql in (
        f"""
        SELECT ts.ts AS ts, ts.dur AS dur, ts.state AS state,
               ts.blocked_function AS blocked_function, w.name AS waker
        FROM thread_state ts
        JOIN thread t USING (utid)
        LEFT JOIN thread w ON ts.waker_utid = w.utid
        WHERE {state_filter} AND ts.dur > 0 AND {window}
        ORDER BY ts.ts
        """,
        f"""
        SELECT ts.ts AS ts, ts.dur AS dur, ts.state AS state,
               ts.blocked_function AS blocked_function
        FROM thread_state ts
        JOIN thread t USING (utid)
        WHERE t.name LIKE 'UnityMain' AND ts.dur > 0 AND {window}
        ORDER BY ts.ts
        """,
        f"""
        SELECT ts.ts AS ts, ts.dur AS dur, ts.state AS state
        FROM thread_state ts
        JOIN thread t USING (utid)
        WHERE t.name LIKE 'UnityMain' AND ts.dur > 0 AND {window}
        ORDER BY ts.ts
        """,
    ):
        try:
            state_rows = query_csv(trace, sql, tp=tp)
            break
        except TraceProcessorError:
            state_rows = []
    try:
        present_rows = query_csv(
            trace,
            f"""
            SELECT s.ts AS ts, s.dur AS dur
            FROM slice s
            WHERE s.dur > 0
              AND (s.name LIKE '%WaitForPresent%'
                   OR s.name LIKE '%SwappyVk_queuePresent%'
                   OR s.name LIKE '%SwappyCommon::waitUntil%')
              AND s.ts < {end_ns} AND s.ts + s.dur > {start_ns}
            ORDER BY s.ts
            """,
            tp=tp,
        )
    except TraceProcessorError:
        present_rows = []

    wait_intervals: list[tuple[int, int]] = []
    runnable_intervals: list[tuple[int, int]] = []
    gpu_intervals: list[tuple[int, int]] = []
    states: dict[str, int] = {}
    blocked: dict[str, int] = {}
    wakers: dict[str, int] = {}
    waker_roles: dict[str, int] = {}
    blocked_wait_ns = 0
    attributed_wait_ns = 0  # 有非空 blocked_function 或 waker 的等待纳秒

    def _nullish(raw: str) -> bool:
        u = raw.strip().upper()
        return (not u) or u in {"NULL", "[NULL]", "NONE", "N/A", "(NULL)"}

    for row in state_rows:
        try:
            ts = int(float(row["ts"]))
            dur = int(float(row["dur"]))
        except (KeyError, TypeError, ValueError):
            continue
        if dur <= 0:
            continue
        state = str(row.get("state") or "")
        if state in _RUNNING_STATES:
            continue
        states[state] = states.get(state, 0) + dur
        if state in _RUNNABLE_STATES:
            runnable_intervals.append((ts, ts + dur))
            continue
        if state not in _BLOCKED_STATES:
            continue
        wait_intervals.append((ts, ts + dur))
        blocked_wait_ns += dur
        fn_raw = str(row.get("blocked_function") or "").strip()
        waker_raw = str(row.get("waker") or "").strip()
        fn = "" if _nullish(fn_raw) else fn_raw
        waker = "" if _nullish(waker_raw) else waker_raw
        role = ""
        if fn or waker:
            attributed_wait_ns += dur
        if fn:
            blocked[fn] = blocked.get(fn, 0) + dur
        if waker:
            wakers[waker] = wakers.get(waker, 0) + dur
            role = thread_role(waker)
            waker_roles[role] = waker_roles.get(role, 0) + dur
        hint = f"{fn} {waker}".lower()
        # A8：唤醒源先归一成角色再判方向——线程名里的序号（Job.Worker N）跨局不可比。
        if any(token in hint for token in GPU_WAIT_HINTS) or role == "render":
            gpu_intervals.append((ts, ts + dur))
    present_intervals: list[tuple[int, int]] = []
    for row in present_rows:
        try:
            ts = int(float(row["ts"]))
            dur = int(float(row["dur"]))
        except (KeyError, TypeError, ValueError):
            continue
        if dur > 0:
            present_intervals.append((ts, ts + dur))

    total_ns = sum(f.dur_ns for f in long_frames)
    if total_ns <= 0:
        return result
    wait_starts = [begin for begin, _ in wait_intervals]
    runnable_starts = [begin for begin, _ in runnable_intervals]
    present_starts = [begin for begin, _ in present_intervals]
    gpu_starts = [begin for begin, _ in gpu_intervals]
    wait_ns = 0
    runnable_ns = 0
    present_ns = 0
    gpu_ns = 0
    for frame in long_frames:
        wait_ns += _overlap_ns(frame.ts_ns, frame.end_ns, wait_intervals, wait_starts)
        runnable_ns += _overlap_ns(frame.ts_ns, frame.end_ns, runnable_intervals, runnable_starts)
        present_ns += _overlap_ns(frame.ts_ns, frame.end_ns, present_intervals, present_starts)
        gpu_ns += _overlap_ns(frame.ts_ns, frame.end_ns, gpu_intervals, gpu_starts)
    result["wait_ratio"] = min(1.0, wait_ns / total_ns)
    result["runnable_ratio"] = min(1.0, runnable_ns / total_ns)
    result["wait_present_ratio"] = min(1.0, present_ns / total_ns)
    result["wait_gpu_ratio"] = min(1.0, gpu_ns / total_ns)
    # 阻塞等待里几乎都没有 blocked_function/waker → wait_gpu=0 只表示不可判。
    result["wait_gpu_known"] = bool(
        blocked_wait_ns <= 0 or attributed_wait_ns >= max(1, int(blocked_wait_ns * 0.05))
    )
    normal_ns = sum(f.dur_ns for f in normal_frames)
    if normal_ns > 0:
        present_normal_ns = sum(
            _overlap_ns(f.ts_ns, f.end_ns, present_intervals, present_starts) for f in normal_frames
        )
        result["present_ratio_normal"] = min(1.0, present_normal_ns / normal_ns)
    result["states"] = states
    result["blocked"] = blocked
    result["wakers"] = wakers
    result["waker_roles"] = waker_roles
    return result


def _hit_rate_against_intervals(
    sample_ts: list[int],
    intervals: list[tuple[int, int]],
    *,
    coverage_start: int | None = None,
    coverage_end: int | None = None,
) -> float | None:
    """样本落在 intervals 内的命中率；可先裁到 sched 覆盖窗再计分。

    simpleperf 常比 UnityMain ``thread_state`` 早开几百 ms～1s。窗口外样本没有
    sched 对照，计入分母会把本来 ≥0.99 的对齐误打成 0.97。A5 只评估「有
    UnityMain sched 覆盖」的时间窗。
    """
    if not sample_ts or not intervals:
        return None
    ordered = sorted(intervals)
    starts = [a for a, _ in ordered]
    if coverage_start is None:
        coverage_start = ordered[0][0]
    if coverage_end is None:
        coverage_end = max(b for _, b in ordered)
    scored = 0
    hit = 0
    for ts in sample_ts:
        if ts < coverage_start or ts >= coverage_end:
            continue
        scored += 1
        idx = bisect_left(starts, ts)
        if any(
            ordered[j][0] <= ts < ordered[j][1]
            for j in (idx - 1, idx)
            if 0 <= j < len(ordered)
        ):
            hit += 1
    if scored <= 0:
        return None
    return hit / scored


def _clock_hit_rate(trace: Path, sample_ts: list[int], tp: Path) -> float | None:
    """参考文档 A5：simpleperf 样本落在 UnityMain `Running` 区间的命中率，应 ≥ 0.99。

    只统计落在 UnityMain ``thread_state`` 覆盖窗内的样本（simpleperf 早到的
    预热样本不进分母）。命中对照用 on-CPU 的 ``Running`` 区间。
    """
    if not sample_ts:
        return None
    try:
        cov_rows = query_csv(
            trace,
            """
            SELECT MIN(ts.ts) AS start_ns, MAX(ts.ts + ts.dur) AS end_ns
            FROM thread_state ts
            JOIN thread t USING (utid)
            WHERE t.name = 'UnityMain' AND ts.dur > 0
            """,
            tp=tp,
        )
        run_rows = query_csv(
            trace,
            """
            SELECT ts.ts AS ts, ts.dur AS dur
            FROM thread_state ts
            JOIN thread t USING (utid)
            WHERE t.name = 'UnityMain' AND ts.state = 'Running' AND ts.dur > 0
            ORDER BY ts.ts
            """,
            tp=tp,
        )
    except TraceProcessorError:
        return None
    intervals: list[tuple[int, int]] = []
    for row in run_rows:
        try:
            ts = int(float(row.get("ts", "")))
            dur = int(float(row.get("dur", "")))
        except (TypeError, ValueError):
            continue
        if dur > 0:
            intervals.append((ts, ts + dur))
    if not intervals:
        return None
    cov_start = cov_end = None
    if cov_rows:
        try:
            cov_start = int(float(cov_rows[0].get("start_ns") or ""))
            cov_end = int(float(cov_rows[0].get("end_ns") or ""))
        except (TypeError, ValueError):
            cov_start = cov_end = None
    return _hit_rate_against_intervals(
        sample_ts,
        intervals,
        coverage_start=cov_start,
        coverage_end=cov_end,
    )


def _clock_stats(trace: Path, tp: Path) -> list[dict[str, object]]:
    """A5①：从 stats 表挑出会破坏跨源对齐的项（时钟同步错误 / 负时间戳丢弃）。

    只拦真正的错误：跳过 info 级 `*_cache_miss/_cache_hit`，以及 notice 级
    `ftrace_setup_errors` 等与对齐无关的噪声（真实健康 trace 里就有它们）。
    """
    try:
        rows = query_csv(
            trace,
            "SELECT name, value, severity FROM stats WHERE value > 0",
            tp=tp,
        )
    except TraceProcessorError:
        return []
    blocking: list[dict[str, object]] = []
    for row in rows:
        name = str(row.get("name") or "")
        low = name.lower()
        sev = str(row.get("severity") or "").lower()
        try:
            value = float(row.get("value") or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value <= 0:
            continue
        if "cache_miss" in low or "cache_hit" in low:
            continue  # 良性缓存未命中，不影响对齐
        clock_fail = ("clock_sync" in low or "clock sync" in low) and any(
            k in low for k in ("fail", "error", "drop", "negative")
        )
        neg_ts = "negative" in low and ("timestamp" in low or "ts" in low or "time" in low)
        sev_err = sev in ("error", "data_loss") and any(
            k in low for k in ("clock", "sync", "timestamp", "negative", "drop")
        )
        if clock_fail or neg_ts or sev_err:
            blocking.append({"name": name, "value": value, "severity": sev})
    return blocking


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _thermal_from_timeseries(path: Path, start_ns: int, end_ns: int) -> dict[str, object]:
    """从 thermal_timeseries.csv 取 [start_ns, end_ns] 窗口内的峰值温度与 Thermal Status。

    boot_s 列是设备开机秒数（≈ BOOTTIME），与 Perfetto 帧/频率同一条时间轴。
    """
    try:
        rows = list(csv.DictReader(path.read_text(encoding="utf-8").splitlines()))
    except OSError:
        return {}
    if not rows:
        return {}

    def _num(value: object) -> float | None:
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None

    points: list[tuple[int | None, float | None, float | None]] = []
    for row in rows:
        boot_s = _num(row.get("boot_s"))
        points.append(
            (
                None if boot_s is None else int(boot_s * 1_000_000_000),
                _num(row.get("peak_c")),
                _num(row.get("thermal_status")),
            )
        )
    if end_ns > start_ns:
        windowed = [p for p in points if p[0] is not None and start_ns <= p[0] <= end_ns]
        if windowed:
            points = windowed
    peaks = [p[1] for p in points if p[1] is not None]
    if not peaks:
        return {}
    info: dict[str, object] = {"peak_c": max(peaks), "samples_in_window": len(points)}
    statuses = [p[2] for p in points if p[2] is not None]
    if statuses:
        code = int(statuses[-1])
        info["status_code"] = code
        info["status_label"] = _THERMAL_STATUS_LABELS.get(code, "UNKNOWN")
    return info


def _thermal_info(root: Path, start_ns: int = 0, end_ns: int = 0) -> dict[str, object]:
    """读取 collect_thermal.py 输出：优先时间序列按帧窗口取峰值，退化到摘要快照。"""
    ts_path = next(
        (
            p
            for p in (
                root / "thermal_timeseries.csv",
                root / "thermal" / "thermal_timeseries.csv",
            )
            if p.exists()
        ),
        None,
    )
    if ts_path is not None:
        info = _thermal_from_timeseries(ts_path, start_ns, end_ns)
        if info:
            return info
    for rel in ("thermal_summary.json", "thermal/thermal_summary.json"):
        path = root / rel
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        info: dict[str, object] = {}
        for key in ("peak_c", "max_c", "peak_temp_c"):
            raw = data.get(key)
            if raw is None:
                continue
            try:
                info["peak_c"] = float(raw)
                break
            except (TypeError, ValueError):
                continue
        label = data.get("thermal_status_label")
        if isinstance(label, str) and label:
            info["status_label"] = label
        status = data.get("thermal_status")
        if isinstance(status, int):
            info["status_code"] = status
        if info:
            return info
    return {}


def ingest_session_dir(
    session_dir: Path,
    *,
    tp: Path | None = None,
    budget_ms: float = BUDGET_MS,
    min_frames: int = 30,
) -> SessionMetrics:
    """Reduce one capture directory into fixed-unit frame metrics for the MVP shell."""
    root = Path(session_dir)
    meta = _metadata(root)
    trace = root / "system.perfetto-trace"
    if not trace.exists():
        raise IngestError(f"missing Perfetto trace: {trace}")
    # A10：为这份归档启动 warm session（trace 只解析一次），并建立 fs_* 视图；
    # 之后本条链路的所有查询复用该会话，能读视图的读视图，否则查标准库原始表。
    _activate_session(trace, tp)
    package = str(meta.get("package", "com.Unity.com.unity.multiplayer.samples.coop"))
    notes: list[str] = []
    try:
        frames, unity_threads, frame_source, fs_stats = _get_trace_frames(
            trace, package, Path(tp or TRACE_PROCESSOR)
        )
    except TraceProcessorError as exc:
        raise IngestError(str(exc)) from exc

    frame_ms = [f.dur_ns / 1_000_000 for f in frames if f.dur_ns > 0]
    notes.append(f"帧窗口来源={frame_source}; fs 计数器组数={len(fs_stats)}")
    start_ns = min((f.ts_ns for f in frames), default=0)
    end_ns = max((f.end_ns for f in frames), default=0)
    mean = sum(frame_ms) / len(frame_ms) if frame_ms else 0.0
    p95 = _percentile(frame_ms, 0.95)
    over_ratio = sum(v > budget_ms for v in frame_ms) / len(frame_ms) if frame_ms else 0.0
    label = str(meta.get("apk_label", meta.get("version", "current"))).strip().lower()
    version = "baseline" if label in {"baseline", "base", "old", "before", "a", "0"} else "current"
    session_id = str(meta.get("session_id", root.name))
    device = str(meta.get("machine", meta.get("device", "unknown")))
    scene = str(meta.get("scene", meta.get("scene_segment", "unknown")))
    # A8：段身份 = 段名 + 出现次序。fs.seg 能给出真实段区间时以它为准；
    # 拿不到（老采集包）就退化成「只有一个 #1 段」。
    segments = _fill_segment_stats(
        _segments_from_fs_seg(trace, tp=Path(tp or TRACE_PROCESSOR), capture_end_ns=end_ns),
        frames,
        budget_ms=budget_ms,
    )
    scene_key = segment_key(scene, 1)
    if segments:
        dominant = max(segments, key=lambda s: int(s.get("frames") or 0))
        if scene in ("", "unknown") or scene not in {str(s["name"]) for s in segments}:
            scene = str(dominant["name"])
        scene_key = str(dominant["key"])
        detail = " ".join(
            f"{s['key']}({int(s.get('frames') or 0)}帧,超预算"
            f"{float(s.get('over_budget_ratio') or 0):.0%})"
            for s in segments
        )
        if len(segments) > 1:
            notes.append(
                f"段分解 {len(segments)} 段：{detail}；主段={scene_key}"
                "（跨局按「段名#出现次序」对齐，不把同名不同次合并）"
            )
        else:
            notes.append(f"段身份键={scene_key}（单段）")
    thread_roles: dict[str, int] = {}
    try:
        thread_roles = _thread_role_counts(trace, package, Path(tp or TRACE_PROCESSOR))
        if thread_roles:
            notes.append(
                "线程角色归一："
                + " ".join(f"{k}={v}" for k, v in sorted(thread_roles.items()))
                + "（跨局只比角色，utid/序号只在本份 trace 内有效）"
            )
    except TraceProcessorError as exc:
        notes.append(f"线程角色归一无数据: {exc}")
    clock = _build_clock_context(root, trace, meta, tp=Path(tp or TRACE_PROCESSOR))
    notes = list(clock.notes or []) + notes
    wait_present = 0.0
    wait_commands = 0.0
    runnable = 0.0
    try:
        wait_present = _slice_ratio(
            trace, "UnityMain", "%WaitForPresent%", tp=Path(tp or TRACE_PROCESSOR),
            start_ns=start_ns, end_ns=end_ns,
        )
        wait_commands = _slice_ratio(
            trace, "UnityGfxDevice%", "%WaitForCommands%", tp=Path(tp or TRACE_PROCESSOR),
            start_ns=start_ns, end_ns=end_ns,
        )
        runnable = _runnable_ratio(
            trace, "UnityMain", tp=Path(tp or TRACE_PROCESSOR),
            start_ns=start_ns, end_ns=end_ns,
        )
    except TraceProcessorError as exc:
        notes.append(f"部分调度/等待指标不可用: {exc}")

    long_wait: dict[str, Any] = {}
    try:
        long_wait = _long_frame_main_thread_wait(
            trace, frames, budget_ms=budget_ms, tp=Path(tp or TRACE_PROCESSOR)
        )
    except TraceProcessorError as exc:
        notes.append(f"长帧主线程等待占比不可用: {exc}")
    long_frames = int(long_wait.get("long_frames", 0))
    long_threshold = float(long_wait.get("threshold_ms", 0.0))
    long_wait_ratio = float(long_wait.get("wait_ratio", 0.0))
    long_wait_present = float(long_wait.get("wait_present_ratio", 0.0))
    present_normal = float(long_wait.get("present_ratio_normal", 0.0))
    long_wait_gpu = float(long_wait.get("wait_gpu_ratio", 0.0))
    long_wait_gpu_known = bool(long_wait.get("wait_gpu_known", True))

    def _top3(raw: dict[str, int]) -> str:
        total = sum(raw.values()) or 1
        return " ".join(
            f"{name or '?'}={ns / total:.0%}"
            for name, ns in sorted(raw.items(), key=lambda kv: -kv[1])[:3]
        )

    if long_frames:
        gpu_wait_note = (
            f"唤醒源指向 GPU/呈现={long_wait_gpu:.1%}"
            if long_wait_gpu_known
            else "等 GPU/呈现唤醒=不可判（阻塞函数/唤醒源缺失，勿把 0 当排除）"
        )
        notes.append(
            f"长帧 {long_frames}/{int(long_wait.get('total_frames', 0))} 帧"
            f"(>{long_threshold:.2f}ms = 项目帧预算)："
            f"主线程等待占比={long_wait_ratio:.1%}"
            f"（{gpu_wait_note}；呈现链路 swappy/present 覆盖="
            f"{long_wait_present:.1%}，正常帧={present_normal:.1%}）"
        )
        blocked_note = _top3(long_wait.get("blocked") or {}) or (
            "缺失/NULL" if not long_wait_gpu_known else "无"
        )
        waker_note = _top3(long_wait.get("wakers") or {}) or (
            "缺失/NULL" if not long_wait_gpu_known else "无"
        )
        notes.append(
            f"长帧内主线程状态: {_top3(long_wait.get('states') or {})}"
            f" | 阻塞函数: {blocked_note}"
            f" | 唤醒源: {waker_note}"
        )
    else:
        notes.append(f"没有超过 {long_threshold:.2f}ms 的长帧：长帧主线程等待占比不适用")

    present_pipe = None
    try:
        tp_path = Path(tp or TRACE_PROCESSOR)

        def _pp_query(sql: str) -> list[dict[str, str]]:
            return query_csv(trace, sql, tp=tp_path)

        present_pipe = compute_present_pipeline(
            _pp_query,
            (FrameSpan(ts_ns=f.ts_ns, end_ns=f.end_ns) for f in frames),
            budget_ms=budget_ms,
            only_over_budget=True,
        )
        if present_pipe.note:
            notes.append(present_pipe.note)
    except Exception as exc:  # noqa: BLE001 — 管线延迟为增强项，失败不阻断归约
        notes.append(f"Present 管线延迟不可用: {type(exc).__name__}: {str(exc)[:120]}")
        present_pipe = None

    setpass = 0.0
    particles = 0.0
    try:
        setpass = _counter_avg(
            trace, "setpass", tp=Path(tp or TRACE_PROCESSOR), start_ns=start_ns, end_ns=end_ns
        )
        particles = _counter_avg(
            trace, "particles", tp=Path(tp or TRACE_PROCESSOR), start_ns=start_ns, end_ns=end_ns
        )
    except TraceProcessorError as exc:
        notes.append(f"Perfetto GPU counter 不可用: {exc}")

    fs_dc_avg = float(fs_stats.get("fs.dc", {}).get("avg", 0.0))
    fs_batches_avg = float(fs_stats.get("fs.batches", {}).get("avg", 0.0))
    fs_tris_avg = float(fs_stats.get("fs.tris", {}).get("avg", 0.0))
    fs_verts_avg = float(fs_stats.get("fs.verts", {}).get("avg", 0.0))
    fs_chars_avg = float(fs_stats.get("fs.chars", {}).get("avg", 0.0))
    fs_skinned_avg = float(fs_stats.get("fs.skinned", {}).get("avg", 0.0))
    if fs_stats:
        if fs_stats.get("fs.setpass", {}).get("avg", 0.0) > 0:
            setpass = float(fs_stats["fs.setpass"]["avg"])
        if fs_stats.get("fs.particles", {}).get("avg", 0.0) > 0:
            particles = float(fs_stats["fs.particles"]["avg"])
        notes.append(
            "FsProbe 计数器: "
            f"dc={fs_dc_avg:.0f} setpass={setpass:.0f} particles={particles:.0f} "
            f"batches={fs_batches_avg:.0f} tris={fs_tris_avg:.0f} verts={fs_verts_avg:.0f}"
        )

    # A7 校准：按配置 offset 把渲染统计逐帧对齐回其描述的逻辑帧，
    # 再取「超预算帧」上的 dc/setpass/particles——这才对应「大招段 SetPass 多了 X」。
    fs_offset_frames, fs_offset_source = _fs_probe_offset()
    fs_dc_over_budget = 0.0
    fs_setpass_over_budget = 0.0
    fs_particles_over_budget = 0.0
    fs_aligned_frames = 0
    aligned_fs = _fs_render_stats_aligned(
        trace, frames, fs_offset_frames, tp=Path(tp or TRACE_PROCESSOR)
    )
    if aligned_fs:
        fs_aligned_frames = sum(1 for a in aligned_fs if a)
        over_idx = [
            i for i, f in enumerate(frames) if f.dur_ns > budget_ms * 1_000_000
        ]
        dcs: list[float] = []
        sps: list[float] = []
        pts: list[float] = []
        for i in over_idx:
            sample = aligned_fs[i]
            if not sample:
                continue
            if "fs.dc" in sample:
                dcs.append(sample["fs.dc"])
            if "fs.setpass" in sample:
                sps.append(sample["fs.setpass"])
            if "fs.particles" in sample:
                pts.append(sample["fs.particles"])
        if dcs:
            fs_dc_over_budget = sum(dcs) / len(dcs)
        if sps:
            fs_setpass_over_budget = sum(sps) / len(sps)
        if pts:
            fs_particles_over_budget = sum(pts) / len(pts)
        if over_idx and dcs:
            notes.append(
                f"FsProbe 逐帧对齐(offset={fs_offset_frames}帧, {fs_offset_source})："
                f"超预算帧 dc≈{fs_dc_over_budget:.0f} setpass≈{fs_setpass_over_budget:.0f} "
                f"particles≈{fs_particles_over_budget:.0f}（{len(dcs)} 帧，已对齐 {fs_aligned_frames} 帧）"
            )
        elif over_idx:
            notes.append(
                f"FsProbe 有渲染统计但超预算帧无对齐样本（offset={fs_offset_frames}帧）"
            )
    else:
        notes.append(
            f"FsProbe 渲染统计无法按帧对齐（offset={fs_offset_frames}帧）："
            "用 fs_calibrate 测偏移或确认测试包含 fs.dc 计数器"
        )

    simpleperf_path = root / "simpleperf" / "perf.data"
    top_functions: list[dict[str, Any]] = []
    sp_report: dict[str, Any] = {}
    perf_result: dict[str, Any] = {"measured": False, "source": ""}
    if simpleperf_path.exists():
        symbol_dir, symbol_notes = ensure_session_symbols(
            root,
            meta,
            preferred_zip=Path(DEFAULT_SYMBOLS_ZIP) if DEFAULT_SYMBOLS_ZIP else None,
        )
        notes.extend(symbol_notes)
        if symbol_dir is None:
            symbol_dir = root / "symbols"  # 保持后续 exists() 判定为 False
        sp_report = report_dsos(
            simpleperf_path,
            exe=SIMPLEPERF_WIN,
            symdir=symbol_dir if symbol_dir.exists() else None,
        )
        if sp_report.get("ok"):
            # A6 的全局 report 只保留为热点摘要，不冒充逐帧归因。
            top_functions = sp_report.get("top", [])
            cmd = str(meta.get("simpleperf_cmd", ""))
            if re.search(r"--clockid[= ]boottime", cmd, re.IGNORECASE):
                clockid = "boottime"
            elif re.search(r"--clockid[= ]monotonic", cmd, re.IGNORECASE):
                clockid = "monotonic"
            else:
                clockid = str(sp_report.get("clockid", "unknown"))
            if clockid == "monotonic":
                if clock.monotonic_offset_ns is None:
                    notes.append("simpleperf 使用 MONOTONIC，但 trace 没有 MONOTONIC clock_snapshot，样本无法换算 BOOTTIME")
                else:
                    notes.append(f"simpleperf MONOTONIC 已换算 BOOTTIME，offset_ns={clock.monotonic_offset_ns}")
            elif clockid == "boottime":
                notes.append(f"simpleperf BOOTTIME，manifest offset_ns={clock.simpleperf_offset_ns}")
            else:
                notes.append(f"simpleperf clockid={clockid}，与 Perfetto 对齐需复核")
            if not symbol_dir.exists():
                notes.append("未提供 symbols/ 目录；simpleperf 只能还原到 DSO/原生符号，无法映射 C# 方法")
        else:
            notes.append(f"simpleperf 符号/报告不可用: {sp_report.get('error', 'unknown error')}")

        # A6/A9/A11：先用 trace_processor 读取 proto/perf_sample；失败才用 script 文本。
        # 这里严格按「超预算帧」逐帧归属，不再使用动态中位数长帧或窗口级 fallback。
        if sp_report.get("ok"):
            if clockid == "monotonic" and clock.monotonic_offset_ns is not None:
                to_boottime = clock.monotonic_to_boottime
            elif clockid == "boottime" and clock.simpleperf_offset_ns is not None:
                def _to_boottime(t_ns: int, _off=clock.simpleperf_offset_ns) -> int:
                    return t_ns + _off
                to_boottime = _to_boottime
            else:
                to_boottime = None
            method_map = load_method_map(next((p for p in (root / "MethodMap.tsv", root / "symbols" / "MethodMap.tsv") if p.exists()), None))
            line_map = load_line_map(next((p for p in (root / "LineNumberMappings.json", root / "symbols" / "LineNumberMappings.json") if p.exists()), None))
            perf_frames = [PerfFrame(seq=i + 1, ts_ns=f.ts_ns, dur_ns=f.dur_ns) for i, f in enumerate(frames)]
            if to_boottime is None:
                notes.append("simpleperf 时钟不可换算 BOOTTIME，逐帧归因跳过（不填 perf_*）")
            candidates: list[tuple[Path, str]] = []
            proto_path = simpleperf_path.parent / "cpu.simpleperf.proto"
            if not proto_path.exists():
                imp = dump_perf_proto(simpleperf_path, proto_path, exe=SIMPLEPERF_WIN)
                if not imp.get("ok"):
                    notes.append(f"simpleperf dump 失败: {imp.get('reason')}")
            if proto_path.exists():
                candidates.append((proto_path, "simpleperf dump → trace_processor"))
            candidates.append((simpleperf_path, "trace_processor 直接读 perf.data"))
            sym_ok = symbol_dir.exists()
            for cand, label in (candidates if to_boottime is not None else ()):
                if cand.name == "perf.data":
                    cand = _ensure_symbolized(
                        cand,
                        Path(tp or TRACE_PROCESSOR),
                        symbol_dir=symbol_dir if sym_ok else None,
                    )
                    if cand.name == "perf.bundle.tar":
                        label = f"{label}+bundle"
                samples, source = samples_from_trace(cand, tp=Path(tp or TRACE_PROCESSOR), thread_pattern="UnityMain%")
                if not samples:
                    continue
                perf_result = attribute_samples(
                    perf_frames, samples, budget_ms=budget_ms, to_boottime=to_boottime,
                    method_map=method_map, line_map=line_map, source=f"{label};{source}",
                )
                if perf_result.get("measured"):
                    # 有符号目录但 TP 仍几乎全是地址 → 再试 simpleperf --symfs
                    cov = float(perf_result.get("symbol_coverage", 0.0) or 0.0)
                    if sym_ok and cov < SYMBOL_COVERAGE_MIN:
                        notes.append(
                            f"TraceProcessor 符号覆盖仅 {cov:.0%}，改用 simpleperf --symfs 重试"
                        )
                    else:
                        break
            need_script = to_boottime is not None and (
                not perf_result.get("measured")
                or (
                    sym_ok
                    and float(perf_result.get("symbol_coverage", 0.0) or 0.0) < SYMBOL_COVERAGE_MIN
                )
            )
            if need_script:
                samples, source = samples_from_script(
                    simpleperf_path, exe=SIMPLEPERF_WIN,
                    symdir=symbol_dir if sym_ok else None,
                )
                if samples:
                    alt = attribute_samples(
                        perf_frames, samples, budget_ms=budget_ms, to_boottime=to_boottime,
                        method_map=method_map, line_map=line_map, source=source,
                    )
                    if alt.get("measured") and float(alt.get("symbol_coverage", 0.0) or 0.0) >= float(
                        perf_result.get("symbol_coverage", 0.0) or 0.0
                    ):
                        perf_result = alt
            if perf_result.get("measured"):
                notes.append(
                    f"simpleperf 逐帧归因：超预算帧 {perf_result['over_budget_frames']} 帧，"
                    f"样本 {perf_result['over_budget_samples']}，"
                    f"top 函数 {len(perf_result['top_over_budget'])} 个；"
                    f"来源={perf_result['source']}"
                )
            else:
                notes.append("simpleperf 样本未能按帧归属；不填充逐帧函数/脚本/GC结论")
        else:
            notes.append("simpleperf report 不可用；跳过逐帧调用栈归因")
    else:
        notes.append("未提供 simpleperf/perf.data；CPU 调用栈和逐帧函数证据不可用")

    # 参考文档口径：只保留超预算帧逐帧归因；不再生成自定义的窗口级 script_ms/gc_ratio。
    perf_measured = bool(perf_result.get("measured"))
    perf_source = str(perf_result.get("source", ""))
    perf_sample_total = int(perf_result.get("sample_total", 0) or 0)
    perf_sample_assigned = int(perf_result.get("sample_assigned", 0) or 0)
    perf_frame_count = int(perf_result.get("frames_with_samples", 0) or 0)
    perf_over_budget_samples = int(perf_result.get("over_budget_samples", 0) or 0)
    perf_script_share = float(perf_result.get("script_share", 0.0) or 0.0)
    perf_gc_share = float(perf_result.get("gc_share", 0.0) or 0.0)
    perf_symbol_coverage = float(perf_result.get("symbol_coverage", 0.0) or 0.0)
    perf_script_ms = float(perf_result.get("script_ms", 0.0) or 0.0)
    perf_top_over_budget = list(perf_result.get("top_over_budget") or [])
    perf_top_normal = list(perf_result.get("top_normal") or [])
    perf_top_diff = list(perf_result.get("diff") or [])
    perf_frames = list(perf_result.get("frames") or [])
    # A8：逐帧记录带上段身份键，帧只在本段内比分布（跨采集不对帧）。
    if perf_frames and segments:
        for record in perf_frames:
            frame_ts = int(record.get("ts_ns") or 0)
            for seg in segments:
                seg_start = int(seg.get("start_ns") or 0)
                seg_end = int(seg.get("end_ns") or 0)
                if frame_ts >= seg_start and (seg_end <= seg_start or frame_ts < seg_end):
                    record["segment_key"] = seg["key"]
                    break
    # A7 逐帧深挖：把已对齐的渲染统计挂回同一 frame_seq 的逐帧记录，
    # 这样「这帧掉帧 + 这帧函数归因 + 这帧 dc/setpass/粒子」在同一行，方便逐帧对比。
    if perf_frames and aligned_fs:
        merged = 0
        for record in perf_frames:
            try:
                idx = int(record.get("frame_seq", 0)) - 1
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(aligned_fs) and aligned_fs[idx]:
                sample = aligned_fs[idx]
                if "fs.dc" in sample:
                    record["fs_dc"] = round(sample["fs.dc"], 1)
                if "fs.setpass" in sample:
                    record["fs_setpass"] = round(sample["fs.setpass"], 1)
                if "fs.particles" in sample:
                    record["fs_particles"] = round(sample["fs.particles"], 1)
                merged += 1
        if merged:
            notes.append(
                f"逐帧记录已并入对齐后的渲染统计：{merged} 帧（frame_seq 与 simpleperf 帧窗口一致）"
            )

    # B：应用帧 ↔ 显示帧（token 精确配对）。游戏用 AChoreographer vsyncId 上报
    # (fs.frame -> token)，这里 JOIN 系统 FrameTimeline 表拿到显示侧 on_time/jank/present_type。
    display_frame_joined = 0
    display_jank_frames = 0
    display_jank_ratio = 0.0
    display_on_time_ratio = 0.0
    display_token_source = ""
    token_by_frame = _fs_token_by_frame(trace, tp=Path(tp or TRACE_PROCESSOR))
    if token_by_frame:
        info_by_token, display_token_source = _display_info_by_token(
            trace, tp=Path(tp or TRACE_PROCESSOR)
        )
        records_by_seq = {
            int(r.get("frame_seq", 0)): r for r in perf_frames if isinstance(r, dict)
        }
        jank = 0
        on_time = 0
        on_time_known = 0
        seen = 0
        for app_frame, token in token_by_frame.items():
            info = info_by_token.get(token)
            if not info:
                continue
            seen += 1
            if info.get("jank"):
                jank += 1
            if info.get("on_time") is not None:
                on_time_known += 1
                if info["on_time"]:
                    on_time += 1
            record = records_by_seq.get(app_frame)
            if record is not None:
                record["display_token"] = token
                record["display_jank"] = bool(info.get("jank"))
                if info.get("on_time") is not None:
                    record["display_on_time"] = info["on_time"]
                if info.get("present_type") is not None:
                    record["display_present_type"] = info["present_type"]
        display_frame_joined = seen
        display_jank_frames = jank
        display_jank_ratio = jank / seen if seen else 0.0
        display_on_time_ratio = on_time / on_time_known if on_time_known else 0.0
        if seen:
            notes.append(
                f"应用帧↔显示帧 token 关联：{seen}/{len(token_by_frame)} 帧命中"
                f"（{display_token_source}）；显示侧 jank={jank}（{display_jank_ratio:.1%}），"
                f"on-time={display_on_time_ratio:.1%}"
            )
        else:
            notes.append(
                f"游戏已上报 fs.frame_token（{len(token_by_frame)} 帧），但系统表无匹配 token"
                f"（{display_token_source}）：确认 token 与 display/surface_frame_token 同源"
            )
    else:
        notes.append(
            "无 fs.frame_token：应用帧↔显示帧 token 关联不可用"
            "（确认 FS_PROBE 包含 libfsprobe token 上报，且设备 API≥33 有 AChoreographer vsyncId）"
        )
    clock_hit_rate = (
        _clock_hit_rate(
            trace, list(perf_result.get("sample_ts") or []), Path(tp or TRACE_PROCESSOR)
        )
        if perf_measured
        else None
    )
    if clock_hit_rate is not None:
        notes.append(
            f"simpleperf∩sched 命中率={clock_hit_rate:.3f}"
            f"（A5：仅计 UnityMain sched 覆盖窗内样本，应 ≥0.99）"
        )
    snap_paths = find_csvs(root / "snapdragon")
    # A9：时间窗重叠聚合 → `*_during`（同期，不是同帧 token 归因）。
    gpu_read_bw_during = 0.0
    gpu_busy_avg_during = 0.0
    gpu_freq_min_during = 0.0
    snap: dict[str, Any] = {}
    snap_sample_count = 0
    if snap_paths:
        snap_samples: list[CounterSample] = []
        for snap_csv in snap_paths:
            parsed_snap = parse_csv(
                snap_csv,
                clock=clock,
                time_base=str(meta.get("snapdragon_time_base", "auto")),
                time_unit=str(meta["snapdragon_time_unit"]) if meta.get("snapdragon_time_unit") else None,
            )
            if parsed_snap.get("ok"):
                snap = parsed_snap
                snap_samples.extend(parsed_snap.get("samples", []))
            else:
                notes.append(
                    f"Snapdragon CSV 解析失败: {parsed_snap.get('error', 'unknown error')} "
                    f"({snap_csv.name})"
                )
        snap_sample_count = len(snap_samples)
        if snap.get("ok"):
            if snap_samples and end_ns > start_ns:
                stats = aggregate_window(snap_samples, start_ns, end_ns)
                gpu_read_bw_during = float(stats.get("gpu_read_bw_avg", 0.0))
                gpu_busy_avg_during = float(stats.get("gpu_busy_avg", 0.0))
                gpu_freq_min_during = float(stats.get("gpu_freq_min", 0.0))
            else:
                gpu_read_bw_during = float(snap.get("gpu_read_bw", 0.0))
                gpu_busy_avg_during = float(snap.get("gpu_busy_avg", 0.0))
                gpu_freq_min_during = float(snap.get("gpu_freq_min", 0.0))
            notes.append(
                f"Snapdragon files={len(snap_paths)} time_base={snap.get('time_base')} unit={snap.get('time_unit')} "
                f"rows={snap.get('n_rows')} samples={snap_sample_count} "
                f"cols(busy={snap.get('busy_col')}, read={snap.get('read_col')}, "
                f"write={snap.get('write_col')}, freq={snap.get('freq_col')})"
            )
            if gpu_busy_avg_during <= 0 and gpu_read_bw_during <= 0:
                notes.append(
                    "Snapdragon 已解析但 GPU Busy/读带宽均为 0：检查导出列名"
                    "（GPU Busy/Utilization、Read Bandwidth）与 snapdragon_time_unit / time_base"
                )
            if snap.get("conversion_failures"):
                notes.append(
                    f"Snapdragon {snap.get('conversion_failures')} 行无法换算到 BOOTTIME；"
                    "检查 meta.yaml 的 pc_to_phone_offset_ns / snapdragon_time_unit"
                )
    else:
        stream_path = find_streamline_csv(root)
        if stream_path is not None:
            stream = parse_streamline_csv(stream_path)
            if stream.get("ok"):
                snap = {**stream, "freq_only": False}
                snap_sample_count = int(stream.get("samples") or 0)
                # freq_min 会采到空闲下限（26MHz 这类），拿它判降频永远判不出来；
                # 用 p5 作为「有效最低频率」，跨局才有可比性。
                gpu_freq_min_during = float(stream.get("freq_p5") or stream.get("freq_min", 0.0))
                gpu_busy_avg_during = float(stream.get("busy_pct", 0.0))
                gpu_read_bw_during = float(stream.get("read_bw", 0.0))
                # Streamline CSV is capture-relative (t=0 = gatord start). Map it onto BOOTTIME
                # with the gatord-start anchor (/proc/uptime; fallback: perfetto trace start), then
                # aggregate over the frame window with the SAME time-weighted aggregate_window used
                # by the Snapdragon path — A9 `*_during`（同期，非同帧 token 归因）.
                try:
                    _gstart = float(str(meta.get("gpu_start_boottime_s", "") or 0).strip() or 0)
                except (TypeError, ValueError):
                    _gstart = 0.0
                _series = stream.get("series") or {}
                if _series and end_ns > start_ns:
                    _base_ns = int(_gstart * 1_000_000_000) if _gstart > 0 else clock.capture_start_boottime_ns
                    _key_map = {
                        "freq": "gpu_freq",
                        "read_bw": "gpu_read_bw",
                        "write_bw": "gpu_write_bw",
                        "utilization": "gpu_busy",
                    }
                    _by_ts: dict[int, dict[str, float]] = {}
                    for _metric, _pts in _series.items():
                        _key = _key_map.get(_metric)
                        if not _key:
                            continue
                        for _t_s, _v in _pts:
                            _ts = _base_ns + int(_t_s * 1_000_000_000)
                            _by_ts.setdefault(_ts, {})[_key] = _v
                    if _by_ts:
                        _samples = [
                            CounterSample(ts_ns=_ts, values=_vals)
                            for _ts, _vals in sorted(_by_ts.items())
                        ]
                        _agg = aggregate_window(_samples, start_ns, end_ns)
                        if _agg:
                            if "gpu_freq_min" in _agg:
                                gpu_freq_min_during = _agg["gpu_freq_min"]
                            gpu_busy_avg_during = _agg.get("gpu_busy_avg", gpu_busy_avg_during)
                            gpu_read_bw_during = _agg.get("gpu_read_bw_avg", gpu_read_bw_during)
                            notes.append(
                                f"Streamline 时间列按 BOOTTIME 锚点 {_base_ns / 1e9:.3f}s 映射，"
                                f"并用 aggregate_window 时间加权窗口化到帧区间（*_during）"
                            )
                notes.append(
                    f"Streamline(Mali) {stream_path.name}: rows={stream.get('n_rows')} "
                    f"samples={snap_sample_count} metrics={','.join(stream.get('metrics_found') or [])}"
                )
                notes.append(
                    "Streamline 频率已归一为 Hz（导出单位 "
                    f"{stream.get('freq_unit', 'raw')}），"
                    f"freq_p5(有效最低)={gpu_freq_min_during:.0f} "
                    f"freq_avg={float(stream.get('freq_avg', 0.0)):.0f} "
                    f"freq_max={float(stream.get('freq_max', 0.0)):.0f}"
                )
                if not gpu_busy_avg_during:
                    notes.append(
                        "Streamline 导出里没有 Utilization/Busy 列：GPU 侧用 active cycles + 频率 + "
                        "primitive/tile/bus 计数做证据，不做 Busy% 断言"
                    )
            else:
                notes.append(
                    f"Streamline CSV 解析失败: {stream.get('error', 'unknown error')} ({stream_path.name})"
                )
        elif has_apc_capture(root):
            notes.append(
                "检测到 Arm Streamline 采集目录 (*.apc)，但没有导出 CSV："
                "用 scripts/_summarize_streamline.py 生成 streamline_timeline.csv 后再导入"
            )
        else:
            notes.append(
                "未提供 GPU 计数器数据（Snapdragon CSV / Streamline CSV 都没有）："
                "GPU 分支只能依赖 FsProbe 粒子/SetPass 证据"
            )

    # A5①：stats 表的时钟同步错误 / 负时间戳丢弃 → 跨源对不齐，直接判不可用
    clock_stats_blocking = _clock_stats(trace, Path(tp or TRACE_PROCESSOR))
    for item in clock_stats_blocking:
        notes.append(
            f"时钟对齐告警(stats): {item['name']}={item['value']} ({item['severity']})"
            "——跨源时间可能对不齐"
        )

    quality = evaluate(
        unity_threads=unity_threads,
        frame_count=len(frame_ms),
        simpleperf=sp_report,
        snapdragon=snap or None,
        clock_hit_rate=clock_hit_rate,
        clock_stats_blocking=clock_stats_blocking,
        perf_measured=perf_measured,
        perf_symbol_coverage=perf_symbol_coverage,
        symbol_coverage_min=SYMBOL_COVERAGE_MIN,
        frame_source=frame_source,
        device=device,
    )
    for reason in quality.get("reasons", []):
        notes.append(f"质量门槛: {reason}")
    for warn in quality.get("warnings", []):
        notes.append(f"数据健身度: {warn}")

    clock_alignment_failed = bool(clock_stats_blocking)
    # 符号覆盖不足不再整局 usable=False：Present/GPU/DC 仍可对比；函数级由内核软降级。
    usable = (
        len(frame_ms) >= min_frames
        and unity_threads > 0
        and not clock_alignment_failed
        and bool(quality.get("usable", True))
    )
    reason = None
    if not usable:
        if clock_alignment_failed:
            names = ", ".join(str(i["name"]) for i in clock_stats_blocking[:3])
            reason = (
                f"时钟对齐失败（stats：{names}）；跨源时间对不齐，结论不可信，建议重采"
            )
        elif quality.get("reasons"):
            reason = "；".join(str(r) for r in quality["reasons"][:2])
        else:
            reason = (
                f"有效游戏帧或 Unity 线程不足（frames={len(frame_ms)}, threads={unity_threads}, "
                f"要求 frames≥{min_frames} 且 threads>0）；请在游戏前台实际场景采集"
            )

    # ---- 热/降频判定：不需要 PerfDog ----
    # 频率信号来自 trace 里 atrace "freq" 采到的 cpufreq/gpufreq counter
    # （cpufreq_period_ms=250 抽样），与 GPU Busy / 掉帧率组合判定：
    #   频率明显偏低 且 仍在满负荷/掉帧 → 降频（热墙/功耗墙）；频率低但空闲 → 闲着降频/锁帧。
    cpu_freq_ratio = 1.0
    cpu_freq_half = 1.0
    gpu_freq_ratio = 1.0
    gpu_freq_half = 1.0
    cpu_freq_stats: dict[str, float] = {}
    gpu_freq_stats: dict[str, float] = {}
    try:
        cpu_freq_stats = _freq_counter_stats(
            trace, "cpufreq", tp=Path(tp or TRACE_PROCESSOR),
            start_ns=start_ns, end_ns=end_ns,
        )
    except TraceProcessorError as exc:
        notes.append(f"CPU 频率 counter 不可用: {exc}")
    if cpu_freq_stats:
        cpu_freq_ratio = float(cpu_freq_stats.get("cpufreq_ratio", 1.0))
        cpu_freq_half = float(cpu_freq_stats.get("cpufreq_half_ratio", 1.0))
        notes.append(
            f"CPU 频率(atrace freq→cpufreq)：占峰比={cpu_freq_ratio:.3f} "
            f"后半/前半={cpu_freq_half:.3f} "
            f"peak={cpu_freq_stats.get('cpufreq_peak', 0.0):.0f}Hz "
            f"p50={cpu_freq_stats.get('cpufreq_p50', 0.0):.0f}Hz"
        )
    else:
        notes.append(
            "trace 里没有 cpufreq counter：CPU 降频不可判"
            "（确认 capture config 的 atrace 类别含 freq / cpufreq_period_ms）"
        )
    try:
        gpu_freq_stats = _freq_counter_stats(
            trace, "gpufreq", tp=Path(tp or TRACE_PROCESSOR),
            start_ns=start_ns, end_ns=end_ns,
        )
    except TraceProcessorError as exc:
        notes.append(f"GPU 频率 counter 不可用: {exc}")
    if gpu_freq_stats:
        gpu_freq_ratio = float(gpu_freq_stats.get("gpufreq_ratio", 1.0))
        gpu_freq_half = float(gpu_freq_stats.get("gpufreq_half_ratio", 1.0))
    elif gpu_freq_min_during > 0:
        # trace 无 gpufreq 时退化到 Streamline 的 freq_p5/freq_max（有效最低 vs 峰频）。
        _freq_max = float(snap.get("freq_max") or 0.0)
        if _freq_max > 0:
            gpu_freq_ratio = max(0.0, min(1.0, gpu_freq_min_during / _freq_max))
            notes.append(
                f"GPU 频率(Streamline freq_p5/freq_max)："
                f"{gpu_freq_min_during:.0f}/{_freq_max:.0f}={gpu_freq_ratio:.3f}"
            )

    # 温度锚点：collect_thermal.py 写 dumpsys/sysfs；有 boottime 时间序列时按帧窗口取峰值。
    thermal_peak_c = 0.0
    thermal_status = ""
    thermal = _thermal_info(root, start_ns=start_ns, end_ns=end_ns)
    if thermal.get("peak_c") is not None:
        thermal_peak_c = float(thermal["peak_c"])
        thermal_status = str(thermal.get("status_label") or "")
        _peak = thermal_peak_c
        _n = thermal.get("samples_in_window")
        _scope = f"窗口内 {_n} 采样，" if isinstance(_n, int) and _n > 0 else ""
        _status_txt = f"，Thermal Status={thermal_status}" if thermal_status else ""
        notes.append(
            f"thermal 峰值温度={_peak:.1f}°C{_status_txt}（{_scope}"
            f"{'达到' if _peak >= THERMAL_TEMP_MIN_C else '未达'}"
            f"{THERMAL_TEMP_MIN_C:.0f}°C 佐证线，仅作参考）"
        )

    freq_drop = min(cpu_freq_ratio, cpu_freq_half, gpu_freq_ratio, gpu_freq_half)
    freq_dropped = freq_drop < FREQ_THROTTLE_RATIO
    trend_down = min(cpu_freq_half, gpu_freq_half) < FREQ_TREND_RATIO
    under_load = gpu_busy_avg_during >= GPU_BUSY_LOAD_MIN or over_ratio >= OVER_BUDGET_LOAD_MIN
    thermal_throttled = bool(freq_dropped and under_load)
    if thermal_throttled:
        notes.append(
            f"判定热/降频：频率占峰/趋势最低={freq_drop:.2f}（<{FREQ_THROTTLE_RATIO}）"
            f"且仍重负载/掉帧（gpu_busy_during={gpu_busy_avg_during:.0f}% "
            f"over_budget={over_ratio:.0%}）"
            + ("；后半场频率下行（越打越卡）" if trend_down else "")
            + " → 先降温/重测对照，勿当代码回归硬解"
        )
    elif freq_dropped:
        notes.append(
            f"频率偏低(最低={freq_drop:.2f})但负载不高：更像闲着降频/锁帧，不判热降频"
        )
    present_idle_ratio = long_wait_present
    pp = present_pipe  # may be None

    return SessionMetrics(
        device=device,
        version=version,
        session_id=session_id,
        trace_path=str(trace),
        scene_segment=scene,
        scene_key=scene_key,
        segments=segments,
        thread_roles=thread_roles,
        waker_roles=dict(long_wait.get("waker_roles") or {}),
        trace_content_hash=trace_content_hash(trace),
        usable=usable,
        unusable_reason=reason,
        mean_frame_ms=mean,
        p95_frame_ms=p95,
        over_budget_ratio=over_ratio,
        wait_present_ratio=wait_present,
        wait_commands_ratio=wait_commands,
        runnable_ratio=runnable,
        long_frame_count=long_frames,
        long_frame_threshold_ms=long_threshold,
        long_frame_wait_ratio=long_wait_ratio,
        long_frame_wait_present_ratio=long_wait_present,
        long_frame_wait_gpu_ratio=long_wait_gpu,
        long_frame_wait_gpu_known=long_wait_gpu_known,
        long_frame_present_normal_ratio=present_normal,
        frame_budget_ms=budget_ms,
        frame_count=len(frames),
        cpu_freq_ratio=cpu_freq_ratio,
        thermal_throttled=thermal_throttled,
        thermal_peak_c=thermal_peak_c,
        thermal_status=thermal_status,
        present_idle_ratio=present_idle_ratio,
        present_pipeline_measured=bool(pp.measured) if pp else False,
        present_pipeline_frames=int(pp.frames_matched) if pp else 0,
        present_gpu_completion_ms=float(pp.gpu_completion_ms) if pp else 0.0,
        present_pending_release_ms=float(pp.pending_release_ms) if pp else 0.0,
        present_queued_buffer_ms=float(pp.queued_buffer_ms) if pp else 0.0,
        present_pipeline_class=str(pp.classification) if pp else "unavailable",
        present_pipeline_source=str(pp.source) if pp else "",
        perf_measured=perf_measured,
        perf_source=perf_source,
        perf_sample_total=perf_sample_total,
        perf_sample_assigned=perf_sample_assigned,
        perf_frame_count=perf_frame_count,
        perf_over_budget_samples=perf_over_budget_samples,
        perf_script_share=perf_script_share,
        perf_gc_share=perf_gc_share,
        perf_symbol_coverage=perf_symbol_coverage,
        perf_script_ms=perf_script_ms,
        perf_top_over_budget=perf_top_over_budget,
        perf_top_normal=perf_top_normal,
        perf_top_diff=perf_top_diff,
        perf_frames=perf_frames,
        clock_hit_rate=clock_hit_rate,
        gpu_read_bw_during=gpu_read_bw_during,
        gpu_busy_avg_during=gpu_busy_avg_during,
        gpu_freq_min_during=gpu_freq_min_during,
        fs_dc_avg=fs_dc_avg,
        fs_batches_avg=fs_batches_avg,
        fs_tris_avg=fs_tris_avg,
        fs_verts_avg=fs_verts_avg,
        fs_chars_avg=fs_chars_avg,
        fs_skinned_avg=fs_skinned_avg,
        fs_offset_frames=fs_offset_frames,
        fs_offset_source=fs_offset_source,
        fs_dc_over_budget=fs_dc_over_budget,
        fs_setpass_over_budget=fs_setpass_over_budget,
        fs_particles_over_budget=fs_particles_over_budget,
        fs_aligned_frames=fs_aligned_frames,
        display_frame_joined=display_frame_joined,
        display_jank_frames=display_jank_frames,
        display_jank_ratio=display_jank_ratio,
        display_on_time_ratio=display_on_time_ratio,
        display_token_source=display_token_source,
        frame_source=frame_source,
        setpass=setpass,
        particles=particles,
        top_functions=top_functions,
        notes=notes,
    )

