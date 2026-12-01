from __future__ import annotations

import csv
import io
import subprocess
from pathlib import Path

from perf_agent.ingest.paths import TRACE_PROCESSOR


class TraceProcessorError(RuntimeError):
    pass


def query_csv(trace: Path, sql: str, *, tp: Path | None = None) -> list[dict[str, str]]:
    """Run one SQL statement; return list of row dicts (CSV)."""
    exe = Path(tp or TRACE_PROCESSOR)
    if not exe.exists():
        raise TraceProcessorError(f"trace_processor missing: {exe}")
    if not trace.exists():
        raise TraceProcessorError(f"trace missing: {trace}")
    proc = subprocess.run(
        [
            str(exe),
            "query",
            "--quiet",
            "--no-agent",
            "--format",
            "csv",
            str(trace),
            sql,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise TraceProcessorError(
            f"query failed ({proc.returncode}): {(proc.stderr or proc.stdout)[:800]}"
        )
    out = proc.stdout.strip()
    if not out:
        return []
    # Multiple statements → blank-line separated; take last non-empty table.
    tables = [t for t in out.split("\n\n") if t.strip()]
    blob = tables[-1] if tables else out
    reader = csv.DictReader(io.StringIO(blob))
    return list(reader)


def scalar(rows: list[dict[str, str]], key: str, default: float = 0.0) -> float:
    if not rows:
        return default
    raw = rows[0].get(key, "")
    if raw in (None, "", "NULL", "[NULL]"):
        return default
    try:
        return float(raw)
    except ValueError:
        return default
