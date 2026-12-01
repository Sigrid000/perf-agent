from __future__ import annotations

import csv
import io
from pathlib import Path

# Aliases are matched against normalized column names (lowercase, alnum+space).
# Order matters: more specific patterns first (e.g. "gpu active cycles" before "cycles").
_MALI_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("active_cycles", ("gpu cycles gpu active", "gpu active cycles", "gpu active")),
    # 片段/填充相关计数器必须先匹配，否则会被宽的 "cycles"/"primitives" 吞掉。
    ("fragment_shader_cycles", (
        "fragment shader cycles", "frag shader cycles", "fragment cycles",
        "fragment invocations", "frag invocations", "fragment workload",
        "fragments shaded", "fragment count", "fragments",
    )),
    # Mali 的 Shader Core Cycles = 着色核心工作量，是判断「填充/着色负载」的关键；
    # 必须排在 cycles 之前，否则会被宽泛的 "cycles" 别名吞掉。
    ("shader_core_active", ("shader core cycles any workload active", "any workload active")),
    ("shader_core_main", ("shader core cycles main phase active", "main phase active")),
    ("gpu_elapsed", ("gpu elapsed cycles", "gpu elapsed", "elapsed cycles")),
    ("utilization", ("gpu utilization", "mali gpu utilization", "utilization", "busy")),
    ("tiler", ("tiler active", "tiler utilization", "tiler", "tile active")),
    ("tiles", ("fragment tiles", "tiles", "tiles shaded")),
    ("primitives", ("fragment primitives", "primitives", "vertices", "vertices shaded")),
    ("cycles", ("gpu cycles", "cycle count", "cycles", "cycle")),
    ("read_bw", ("read transactions", "bus accesses read", "read bandwidth", "read bytes", "external read", "bandwidth", "gb s", "gpu read")),
    ("write_bw", ("write transactions", "bus accesses write", "write bandwidth", "write bytes", "external write", "gpu write")),
    ("freq", ("gpu clock frequency", "gpu frequency", "frequency", "clock", "mhz", "gpu freq")),
)

_TIME_TOKENS = ("time", "timestamp", "elapsed", "index")

_NAME_TOKENS = ("name", "counter", "metric", "track", "series")
_VALUE_TOKENS = ("value", "sample", "reading", "count")


def _norm(text: str) -> str:
    return "".join(ch.lower() if (ch.isalnum() or ch.isspace()) else " " for ch in text).strip()


def _match_metric(norm_header: str) -> str | None:
    for metric, aliases in _MALI_ALIASES:
        if any(alias in norm_header for alias in aliases):
            return metric
    return None


def _is_time(norm_header: str) -> bool:
    return any(tok in norm_header for tok in _TIME_TOKENS)


def _float(raw: str | None) -> float | None:
    if raw is None:
        return None
    raw = raw.strip().replace(",", "")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _series(rows: list[dict[str, str]], col: str) -> list[float]:
    vals: list[float] = []
    for row in rows:
        v = _float(row.get(col))
        if v is not None:
            vals.append(v)
    return vals


def _avg(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def find_streamline_csv(session_dir: Path) -> Path | None:
    if not session_dir.is_dir():
        return None
    patterns = ("*streamline*.csv", "streamline*.csv", "mali*.csv", "timeline*.csv")
    for pat in patterns:
        hits = sorted(
            p for p in session_dir.rglob(pat)
            if "gpuout.apc" not in p.parts  # apc report dirs also carry timeline CSVs
        )
        if hits:
            return hits[0]
    return None


def has_apc_capture(session_dir: Path) -> bool:
    """Arm Streamline output dir (gatord writes `<name>.apc/`)."""
    return any(session_dir.rglob("*.apc/counters.xml"))


def parse_streamline_csv(path: Path) -> dict:
    """Parse an ARM Streamline counter export into normalized GPU metrics.

    Supports two layouts:
      * wide: one column per counter (headers carry the counter name)
      * long: columns `name`/`counter`/`metric` + `value`
    """
    if not path.exists():
        return {"ok": False, "error": f"missing {path}"}
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    # Streamline CLI/CSV exports often prepend log/progress lines before the real header.
    start = 0
    for i, line in enumerate(lines[:80]):
        if "," not in line:
            continue
        fields = [_norm(f) for f in line.split(",")]
        if any(tok in f for f in fields for tok in _TIME_TOKENS):
            start = i
            break
    body = "\n".join(lines[start:])
    reader = csv.DictReader(io.StringIO(body))
    header = list(reader.fieldnames or [])
    rows = list(reader)
    if not header:
        return {"ok": False, "error": "empty csv header"}

    norm = {h: _norm(h) for h in header}
    name_col = next((h for h in header if any(t in norm[h] for t in _NAME_TOKENS)), None)
    value_col = next((h for h in header if any(t in norm[h] for t in _VALUE_TOKENS)), None)
    time_col = next((h for h in header if _is_time(norm[h])), None)

    per_metric: dict[str, list[float]] = {}
    used_cols: list[str] = []
    series: dict[str, list[list[float]]] = {}  # metric -> [[t_s, value], ...] for time-windowing
    freq_hint = ""  # explicit unit from header/name: ghz | mhz | hz
    if name_col and value_col:
        for row in rows:
            metric = _match_metric(_norm(row.get(name_col, "")))
            val = _float(row.get(value_col))
            if metric and val is not None:
                per_metric.setdefault(metric, []).append(val)
                if metric == "freq":
                    nm = _norm(row.get(name_col, ""))
                    if "ghz" in nm:
                        freq_hint = "ghz"
                    elif "mhz" in nm:
                        freq_hint = "mhz"
                    elif "hz" in nm:
                        freq_hint = "hz"
        used_cols = [name_col, value_col]
    else:
        for col in header:
            nh = norm[col]
            if _is_time(nh):
                continue
            metric = _match_metric(nh)
            if not metric or metric in per_metric:
                continue
            if metric == "freq":
                if "ghz" in nh:
                    freq_hint = "ghz"
                elif "mhz" in nh:
                    freq_hint = "mhz"
                elif "hz" in nh:
                    freq_hint = "hz"
            vals = _series(rows, col)
            if vals:
                per_metric[metric] = vals
                used_cols.append(col)
                if time_col:
                    pts: list[list[float]] = []
                    for row in rows:
                        t = _float(row.get(time_col))
                        v = _float(row.get(col))
                        if t is not None and v is not None:
                            pts.append([t, v])
                    if pts:
                        series[metric] = pts

    active_avg = _avg(per_metric.get("active_cycles", []))
    cycles_avg = _avg(per_metric.get("cycles", []))
    shader_active_avg = _avg(per_metric.get("shader_core_active", []))
    shader_main_avg = _avg(per_metric.get("shader_core_main", []))
    frag_cycles_avg = _avg(per_metric.get("fragment_shader_cycles", []))
    gpu_elapsed_avg = _avg(per_metric.get("gpu_elapsed", []))

    # 着色核心相对活跃度：平均每个 GPU 活跃周期上有多少着色核心在工作（跨局可比，标量）。
    shader_ratio = (
        shader_active_avg / active_avg
        if (active_avg > 0 and shader_active_avg > 0)
        else 0.0
    )

    # 缺失的关键计数器：让上层/模型诚实知道「哪些维度不可判」，而不是把 0 当成真值。
    missing_metrics: list[str] = []
    if not per_metric.get("utilization"):
        missing_metrics.append("utilization")
    if not per_metric.get("fragment_shader_cycles"):
        missing_metrics.append("fragments")
    if not per_metric.get("shader_core_active"):
        missing_metrics.append("shader_core_active")

    # GPU Busy 估计（导出无 Utilization 列时）：优先 utilization → GPU elapsed → shader → cycles。
    busy_est_pct = 0.0
    if per_metric.get("utilization"):
        busy_est_pct = _avg(per_metric["utilization"])
    elif active_avg > 0 and gpu_elapsed_avg > 0:
        busy_est_pct = min(100.0, 100.0 * active_avg / gpu_elapsed_avg)
    elif active_avg > 0 and shader_active_avg > 0:
        busy_est_pct = min(100.0, 100.0 * active_avg / shader_active_avg)
    elif active_avg > 0 and cycles_avg > 0:
        busy_est_pct = min(100.0, 100.0 * active_avg / cycles_avg)

    freq_vals = per_metric.get("freq") or []
    # 频率单位：优先用表头/名称里显式的 GHz/MHz/Hz，其次按量级猜测。
    freq_unit = "raw"
    if freq_vals:
        if freq_hint == "ghz":
            freq_vals = [v * 1e9 for v in freq_vals]
            freq_unit = "ghz"
        elif freq_hint == "mhz":
            freq_vals = [v * 1e6 for v in freq_vals]
            freq_unit = "mhz"
        else:
            fmax = max(freq_vals)
            if fmax < 1e2:
                freq_vals = [v * 1e9 for v in freq_vals]
                freq_unit = "ghz"
            elif fmax < 1e6:
                freq_vals = [v * 1e6 for v in freq_vals]
                freq_unit = "mhz"
            else:
                freq_unit = "hz"
    freq_pos = [v for v in freq_vals if v > 0]
    freq_avg_hz = _avg(freq_vals)
    # 真实 GPU Busy%：GPU_ACTIVE cycles ÷ (时长 × 频率)。用现有计数器算，
    # 不依赖导出里的 Utilization 列，也不需要重采。
    busy_real_pct = 0.0
    act_pts = series.get("active_cycles") or []
    if act_pts and freq_avg_hz > 0:
        dur = act_pts[-1][0] - act_pts[0][0]
        if dur > 0:
            busy_real_pct = min(
                100.0, 100.0 * sum(v for _, v in act_pts) / (dur * freq_avg_hz)
            )

    result = {
        "ok": True,
        "source": "streamline",
        "path": str(path),
        "n_rows": len(rows),
        "used_columns": used_cols,
        "metrics_found": sorted(per_metric),
        "utilization": _avg(per_metric.get("utilization", [])),
        "busy_pct": _avg(per_metric.get("utilization", [])),
        "busy_est_pct": busy_est_pct,
        "busy_real_pct": busy_real_pct,
        "primitives": _avg(per_metric.get("primitives", [])),
        "fragments": frag_cycles_avg,
        "fragments_source": "fragments" if per_metric.get("fragment_shader_cycles") else (
            "primitives" if per_metric.get("primitives") else "missing"
        ),
        "tiles": _avg(per_metric.get("tiles", [])),
        "tiler": _avg(per_metric.get("tiler", [])),
        "active_cycles": active_avg,
        "cycles": cycles_avg,
        "gpu_elapsed": gpu_elapsed_avg,
        "shader_core_active": shader_active_avg,
        "shader_core_main": shader_main_avg,
        "shader_ratio": shader_ratio,
        "missing_metrics": missing_metrics,
        "read_bw": _avg(per_metric.get("read_bw", [])),
        "write_bw": _avg(per_metric.get("write_bw", [])),
        "freq_avg": _avg(freq_vals),
        "freq_unit": freq_unit,
        "freq_min": min(freq_pos, default=0.0),
        "freq_p5": (
            sorted(freq_pos)[max(1, int(len(freq_pos) * 0.05)) - 1] if freq_pos else 0.0
        ),
        "freq_max": max(freq_vals) if freq_vals else 0.0,
        "samples": max((len(v) for v in per_metric.values()), default=0),
        "time_col": time_col,
        "series": series,
    }
    return result
