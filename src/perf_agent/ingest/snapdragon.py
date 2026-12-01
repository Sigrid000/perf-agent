from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


_BUSY = ("busy", "utilization", "% busy", "gpu busy")
_READ = ("read total", "read bandwidth", "read bw", "read_bw", "readbandwidth", "gpu read")
_WRITE = ("write total", "write bandwidth", "write bw", "write_bw", "writebandwidth", "gpu write")
_FREQ = ("frequency", "clock", "mhz", "gpu freq")
_TIME = (
    "timestamp",
    "time",
    "elapsed",
    "relative time",
    "时间",
    "时间戳",
    "相对时间",
)


@dataclass
class CounterSample:
    ts_ns: int
    values: dict[str, float]


def _norm(s: str) -> str:
    return "".join(ch.lower() if ch.isalnum() or ch.isspace() else " " for ch in s).strip()


def _pick(header: list[str], aliases: tuple[str, ...]) -> str | None:
    nheaders = [_norm(h) for h in header]
    for alias in aliases:
        needle = _norm(alias)
        for raw, n in zip(header, nheaders):
            if needle in n:
                return raw
    return None


def _unit_from_name(name: str) -> str | None:
    n = _norm(name)
    if "nanosecond" in n or n.endswith(" ns") or "(ns)" in n:
        return "ns"
    if "microsecond" in n or n.endswith(" us") or "(us)" in n or "µs" in n:
        return "us"
    if "millisecond" in n or n.endswith(" ms") or "(ms)" in n:
        return "ms"
    if "second" in n or n.endswith(" s") or "(s)" in n:
        return "s"
    return None


def _infer_unit(values: list[float], explicit: str | None, time_base: str = "auto") -> str:
    if explicit:
        return explicit.lower()
    if not values:
        return "s"
    peak = max(abs(v) for v in values)
    if time_base == "relative":
        if peak > 3.6e9:
            return "ns"
        if peak > 3.6e6:
            return "us"
        if peak > 3.6e3:
            return "ms"
        return "s"
    if peak > 1e17:
        return "ns"
    if peak > 1e14:
        return "us"
    if peak > 1e11:
        return "ms"
    if peak > 1e8:
        return "s"
    return "s"


def _to_ns(value: float, unit: str) -> int:
    scale = {"ns": 1, "us": 1_000, "ms": 1_000_000, "s": 1_000_000_000}.get(unit, 1_000_000_000)
    return int(value * scale)


def _parse_time(raw: str) -> tuple[float, str] | None:
    try:
        return float(raw), "number"
    except ValueError:
        pass
    if ":" in raw:
        parts = raw.strip().split(":")
        if len(parts) in (2, 3):
            try:
                nums = [float(p) for p in parts]
            except ValueError:
                return None
            seconds = nums[-1] + nums[-2] * 60
            if len(nums) == 3:
                seconds += nums[0] * 3600
            return seconds, "relative"
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp(), "absolute"
    except ValueError:
        return None


def _looks_absolute(values: list[float], unit: str) -> bool:
    if not values:
        return False
    scale = {"ns": 1, "us": 1_000, "ms": 1_000_000, "s": 1_000_000_000}.get(unit, 1_000_000_000)
    # Unix epoch seconds are > 1e8; relative captures are normally far below that.
    return max(abs(v) for v in values) * scale > 100_000_000 * 1_000_000_000


def _series(rows: list[dict[str, str]], col: str | None) -> list[float]:
    if not col:
        return []
    out: list[float] = []
    for row in rows:
        raw = (row.get(col) or "").strip()
        if not raw:
            continue
        try:
            out.append(float(raw))
        except ValueError:
            continue
    return out


def parse_csv(
    path: Path,
    *,
    clock: Any | None = None,
    time_unit: str | None = None,
    time_base: str = "auto",
) -> dict:
    """Parse Snapdragon counters and optionally convert the time column to BOOTTIME."""
    if not path.exists():
        return {"ok": False, "error": f"missing {path}"}
    with path.open(encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return {"ok": False, "error": "empty csv header"}
        header = list(reader.fieldnames)
        busy_c = _pick(header, _BUSY)
        read_c = _pick(header, _READ)
        write_c = _pick(header, _WRITE)
        freq_c = _pick(header, _FREQ)
        time_c = _pick(header, _TIME)
        rows = list(reader)

    busy = _series(rows, busy_c)
    read_bw = _series(rows, read_c)
    write_bw = _series(rows, write_c)
    freq = _series(rows, freq_c)
    raw_time = _series(rows, time_c)
    unit = _infer_unit(
        raw_time,
        time_unit or (_unit_from_name(time_c) if time_c else None),
        time_base,
    )
    absolute = False if time_base == "relative" else _looks_absolute(raw_time, unit)
    samples: list[CounterSample] = []
    conversion_failures = 0

    if time_c and len(raw_time) == len(rows):
        for row in rows:
            raw = (row.get(time_c) or "").strip()
            if not raw:
                continue
            parsed_time = _parse_time(raw)
            if parsed_time is None:
                continue
            raw_value, kind = parsed_time
            row_unit = "s" if kind != "number" else unit
            row_absolute = absolute or kind == "absolute"
            ts_ns = _to_ns(raw_value, row_unit)
            if clock is not None:
                try:
                    if time_base == "boottime":
                        pass
                    elif time_base == "relative" or (time_base == "auto" and not row_absolute):
                        ts_ns = clock.relative_to_boottime(ts_ns)
                    elif time_base == "realtime":
                        ts_ns = clock.realtime_to_boottime(ts_ns)
                    else:
                        # Snapdragon is a PC-side tool: default absolute times are PC wall clock.
                        ts_ns = clock.pc_wall_to_boottime(ts_ns)
                except Exception:
                    conversion_failures += 1
                    continue
            values: dict[str, float] = {}
            for key, col in (
                ("gpu_busy", busy_c),
                ("gpu_read_bw", read_c),
                ("gpu_write_bw", write_c),
                ("gpu_freq", freq_c),
            ):
                raw_v = (row.get(col) or "").strip() if col else ""
                if not raw_v:
                    continue
                try:
                    values[key] = float(raw_v)
                except ValueError:
                    continue
            if values:
                samples.append(CounterSample(ts_ns=ts_ns, values=values))

    def avg(xs: list[float]) -> float:
        return sum(xs) / len(xs) if xs else 0.0

    def mx(xs: list[float]) -> float:
        return max(xs) if xs else 0.0

    freq_only = bool(freq) and not busy and not read_bw
    return {
        "ok": True,
        "path": str(path),
        "n_rows": len(rows),
        "columns": header,
        "busy_col": busy_c,
        "read_col": read_c,
        "write_col": write_c,
        "freq_col": freq_c,
        "time_col": time_c,
        "time_unit": unit,
        "time_base": "absolute" if absolute else "relative",
        "samples": samples,
        "conversion_failures": conversion_failures,
        "gpu_busy_avg": avg(busy),
        "gpu_busy_max": mx(busy),
        "gpu_read_bw": avg(read_bw),
        "gpu_read_bw_max": mx(read_bw),
        "gpu_write_bw": avg(write_bw),
        "gpu_freq_avg": avg(freq),
        "gpu_freq_min": min(freq) if freq else 0.0,
        "freq_only": freq_only,
    }


def aggregate_window(
    samples: list[CounterSample],
    start_ns: int,
    end_ns: int,
) -> dict[str, float]:
    """Time-weighted step-function aggregation over a frame or scene window."""
    if not samples or end_ns <= start_ns:
        return {}
    ordered = sorted(samples, key=lambda s: s.ts_ns)
    active: CounterSample | None = None
    weighted: dict[str, float] = {}
    max_values: dict[str, float] = {}
    min_values: dict[str, float] = {}
    total_ns = 0

    for sample in ordered:
        if sample.ts_ns <= start_ns:
            active = sample
            continue
        if active is None:
            active = sample
            continue
        seg_start = max(active.ts_ns, start_ns)
        seg_end = min(sample.ts_ns, end_ns)
        if seg_end > seg_start:
            weight = seg_end - seg_start
            total_ns += weight
            for key, value in active.values.items():
                weighted[key] = weighted.get(key, 0.0) + value * weight
                max_values[key] = max(max_values.get(key, value), value)
                min_values[key] = min(min_values.get(key, value), value)
        active = sample
        if sample.ts_ns >= end_ns:
            break

    if active is not None and active.ts_ns < end_ns:
        seg_start = max(active.ts_ns, start_ns)
        if end_ns > seg_start:
            weight = end_ns - seg_start
            total_ns += weight
            for key, value in active.values.items():
                weighted[key] = weighted.get(key, 0.0) + value * weight
                max_values[key] = max(max_values.get(key, value), value)
                min_values[key] = min(min_values.get(key, value), value)

    if total_ns <= 0:
        return {}
    result: dict[str, float] = {"window_ns": float(total_ns)}
    for key, value in weighted.items():
        result[f"{key}_avg"] = value / total_ns
        result[f"{key}_max"] = max_values[key]
        result[f"{key}_min"] = min_values[key]
    return result


def find_csvs(snap_dir: Path) -> list[Path]:
    if not snap_dir.is_dir():
        return []
    return sorted(snap_dir.glob("*.csv"))


def find_csv(snap_dir: Path) -> Path | None:
    csvs = find_csvs(snap_dir)
    return csvs[0] if csvs else None

