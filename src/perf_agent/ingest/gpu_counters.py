from __future__ import annotations

from pathlib import Path

from perf_agent.ingest.streamline import _avg, _match_metric, _norm, parse_streamline_csv
from perf_agent.ingest.trace_processor import TraceProcessorError, query_csv

_GPU_SQL = """
select ct.name as name, avg(c.value) as value
from counter c
join counter_track ct on c.track_id = ct.id
where lower(ct.name) glob '*gpu*'
   or lower(ct.name) glob '*mali*'
   or lower(ct.name) glob '*adreno*'
group by ct.name
"""


def find_gpu_counters_csv(session_dir: Path) -> Path | None:
    if not session_dir.is_dir():
        return None
    for pat in ("*gpu*counter*.csv", "*gpu_counters*.csv", "*gpu*counter*.csv"):
        hits = sorted(session_dir.rglob(pat))
        if hits:
            return hits[0]
    return None


def parse_gpu_counters_csv(path: Path) -> dict:
    data = parse_streamline_csv(path)
    if data.get("ok"):
        data["source"] = "gpu_counters_csv"
    return data


def query_perfetto_gpu_counters(trace: Path, *, tp: Path | None = None) -> dict:
    """Read Perfetto `gpu.counters` (Adreno/Mali) counter tracks from a trace.

    On devices whose build does not register the gpu.counters producer this
    returns ``{"ok": False, ...}`` instead of failing the whole ingest.
    """
    try:
        rows = query_csv(trace, _GPU_SQL, tp=tp)
    except TraceProcessorError as exc:
        return {"ok": False, "source": "perfetto_gpu_counters", "error": str(exc)}
    if not rows:
        return {
            "ok": False,
            "source": "perfetto_gpu_counters",
            "error": "no gpu/* counter tracks (gpu.counters unavailable on this build)",
        }

    buckets: dict[str, list[float]] = {}
    names_used: list[str] = []
    for row in rows:
        name = row.get("name") or ""
        metric = _match_metric(_norm(name))
        try:
            val = float(row.get("value") or 0.0)
        except ValueError:
            continue
        if not metric:
            continue
        buckets.setdefault(metric, []).append(val)
        names_used.append(name)

    if not buckets:
        return {
            "ok": False,
            "source": "perfetto_gpu_counters",
            "error": (
                f"{len(rows)} gpu-ish counter tracks but none matched known "
                f"metrics (e.g. {[r.get('name') for r in rows[:3]]})"
            ),
        }

    active_avg = _avg(buckets.get("active_cycles", []))
    shader_avg = _avg(buckets.get("shader_core_active", []))
    missing = [m for m in ("utilization", "fragments", "shader_core_active") if not buckets.get(m)]
    return {
        "ok": True,
        "source": "perfetto_gpu_counters",
        "n_tracks": len(rows),
        "used_tracks": names_used,
        "utilization": _avg(buckets.get("utilization", [])),
        "fragments": _avg(buckets.get("fragment_shader_cycles", [])),
        "tiler": _avg(buckets.get("tiler", [])),
        "cycles": _avg(buckets.get("cycles", [])),
        "active_cycles": active_avg,
        "shader_core_active": shader_avg,
        "shader_ratio": (shader_avg / active_avg) if (active_avg > 0 and shader_avg > 0) else 0.0,
        "missing_metrics": missing,
        "read_bw": _avg(buckets.get("read_bw", [])),
        "freq_min": min(buckets["freq"]) if buckets.get("freq") else 0.0,
    }
