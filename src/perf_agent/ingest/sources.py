from __future__ import annotations

from pathlib import Path

from perf_agent.ingest.gpu_counters import (
    find_gpu_counters_csv,
    parse_gpu_counters_csv,
    query_perfetto_gpu_counters,
)
from perf_agent.ingest.streamline import find_streamline_csv, parse_streamline_csv
from perf_agent.models import SessionMetrics


def _find_trace(session_dir: Path) -> Path | None:
    if not session_dir.is_dir():
        return None
    for pat in ("system.perfetto-trace", "*.perfetto-trace", "*.pftrace", "*.perfetto"):
        hits = sorted(session_dir.rglob(pat))
        if hits:
            return hits[0]
    return None


def _apply(metrics: SessionMetrics, data: dict) -> None:
    util = float(data.get("utilization", 0.0) or 0.0)
    frag = float(data.get("fragments", 0.0) or 0.0)
    tiler = float(data.get("tiler", 0.0) or 0.0)
    cycles = float(data.get("cycles", 0.0) or 0.0)
    read_bw = float(data.get("read_bw", 0.0) or 0.0)
    freq_min = float(data.get("freq_min", 0.0) or 0.0)

    busy_est = float(data.get("busy_est_pct", 0.0) or 0.0)
    busy_real = float(data.get("busy_real_pct", 0.0) or 0.0)

    metrics.mali_utilization = util
    metrics.mali_fragments = frag
    metrics.mali_tiler = tiler
    metrics.mali_cycles = cycles
    metrics.gpu_shader_active = float(data.get("shader_core_active", 0.0) or 0.0)
    metrics.gpu_shader_ratio = float(data.get("shader_ratio", 0.0) or 0.0)
    missing = data.get("missing_metrics") or []
    metrics.gpu_fill_missing = ",".join(str(m) for m in missing)
    # Bridge into the generic GPU `*_during` fields only where still unset (Snapdragon wins).
    # These are time-window peers (A9), not per-frame token attributions.
    if util > 0 and metrics.gpu_busy_avg_during <= 0:
        metrics.gpu_busy_avg_during = util
    elif busy_real > 0 and metrics.gpu_busy_avg_during <= 0:
        # GPU_ACTIVE cycles ÷ (时长 × 频率)：用现有计数器算出的真实利用率，无需重采。
        metrics.gpu_busy_avg_during = busy_real
    elif busy_est > 0 and metrics.gpu_busy_avg_during <= 0:
        metrics.gpu_busy_avg_during = busy_est
    if read_bw > 0 and metrics.gpu_read_bw_during <= 0:
        metrics.gpu_read_bw_during = read_bw
    if freq_min > 0 and metrics.gpu_freq_min_during <= 0:
        metrics.gpu_freq_min_during = freq_min
    metrics.gpu_source = str(data.get("source", ""))


def attach_gpu_sources(
    session_dir: Path,
    metrics: SessionMetrics,
    *,
    tp: Path | None = None,
) -> list[str]:
    """Attach Mali/Streamline or Perfetto gpu.counters data to a session.

    Resolution order: Streamline CSV (vivo/Mali) -> gpu.counters CSV ->
    Perfetto gpu.counters query on the trace. Missing sources never error; they
    are recorded as a note so the report stays honest about what was available.
    """
    notes: list[str] = []

    sl = find_streamline_csv(session_dir)
    if sl:
        data = parse_streamline_csv(sl)
        if data.get("ok") and (
            data.get("utilization")
            or data.get("fragments")
            or data.get("busy_est_pct")
            or data.get("busy_real_pct")
            or data.get("shader_core_active")
        ):
            _apply(metrics, data)
            miss = data.get("missing_metrics") or []
            notes.append(
                "Mali/Streamline: util={:.0f}% busy_real={:.0f}% busy≈{:.0f}%(est) "
                "shader_core_active={:.0f} shader_ratio={:.1f} tiles={:.0f} primitives={:.0f} "
                "fragments={:.0f} tiler={:.0f} read_bw={:.1f} freq_min={:.0f}".format(
                    data.get("utilization", 0.0),
                    data.get("busy_real_pct", 0.0),
                    data.get("busy_est_pct", 0.0),
                    data.get("shader_core_active", 0.0),
                    data.get("shader_ratio", 0.0),
                    data.get("tiles", 0.0),
                    data.get("primitives", 0.0),
                    data.get("fragments", 0.0),
                    data.get("tiler", 0.0),
                    data.get("read_bw", 0.0),
                    data.get("freq_min", 0.0),
                )
            )
            if miss:
                notes.append(
                    "GPU 关键计数器缺失："
                    + ",".join(str(m) for m in miss)
                    + "（相关维度不可判，勿把 0 当真值）"
                )
            metrics.notes.extend(notes)
            return notes

    gc = find_gpu_counters_csv(session_dir)
    if gc:
        data = parse_gpu_counters_csv(gc)
        if data.get("ok"):
            _apply(metrics, data)
            notes.append(
                "Perfetto gpu.counters(CSV): util={:.0f}% fragments={:.0f} bw={:.1f}".format(
                    data.get("utilization", 0.0),
                    data.get("fragments", 0.0),
                    data.get("read_bw", 0.0),
                )
            )
            metrics.notes.extend(notes)
            return notes

    trace = _find_trace(session_dir)
    if trace is not None:
        data = query_perfetto_gpu_counters(trace, tp=tp)
        if data.get("ok"):
            _apply(metrics, data)
            notes.append(
                "Perfetto gpu.counters: util={:.0f}% fragments={:.0f} bw={:.1f}".format(
                    data.get("utilization", 0.0),
                    data.get("fragments", 0.0),
                    data.get("read_bw", 0.0),
                )
            )
            metrics.notes.extend(notes)
            return notes
        notes.append(f"gpu.counters 不可用：{data.get('error', 'unknown')}")

    notes.append("未发现 Mali/Streamline 或 gpu.counters 数据（GPU 侧仅 FsProbe/Busy 可用）")
    metrics.notes.extend(notes)
    return notes
