from __future__ import annotations

import re
import subprocess
from pathlib import Path

from perf_agent.ingest.paths import SIMPLEPERF_WIN


def report_dsos(
    perf_data: Path,
    *,
    exe: Path | None = None,
    top_n: int = 20,
    symdir: Path | None = None,
) -> dict:
    """Parse `simpleperf report --sort dso` + symbol table."""
    sp = Path(exe or SIMPLEPERF_WIN)
    if not perf_data.exists():
        return {"ok": False, "error": f"missing {perf_data}", "samples": 0, "top": []}
    base = [str(sp), "report", "-i", str(perf_data)]
    if symdir and symdir.exists():
        base.extend(["--symdir", str(symdir)])
    header = subprocess.run(
        [*base, "--sort", "dso"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if header.returncode != 0 and symdir and symdir.exists():
        base = [str(sp), "report", "-i", str(perf_data)]
        header = subprocess.run(
            [*base, "--sort", "dso"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    if header.returncode != 0:
        return {
            "ok": False,
            "error": f"simpleperf report failed ({header.returncode}): {(header.stderr or header.stdout)[:500]}",
            "samples": 0,
            "top": [],
        }
    text = header.stdout or ""
    samples = 0
    m = re.search(r"Samples:\s+(\d+)", text)
    if m:
        samples = int(m.group(1))
    # simpleperf's default clock (no --clockid) is CLOCK_MONOTONIC; --clockid boottime is
    # rejected (EINVAL) on many kernels. Detect explicitly, else default to monotonic so the
    # samples can be mapped onto Perfetto's BOOTTIME axis via the trace clock_snapshot.
    if "clockid boottime" in text or "--clockid boottime" in text:
        clockid = "boottime"
    elif "clockid monotonic" in text or "--clockid monotonic" in text or "--clockid mono" in text:
        clockid = "monotonic"
    else:
        clockid = "monotonic"
    event = "cpu-clock" if "cpu-clock" in text else ("cpu-cycles" if "cpu-cycles" in text else "unknown")
    dsos: list[dict] = []
    for line in text.splitlines():
        mm = re.match(r"^\s*([\d.]+)%\s+(\S.*)$", line)
        if mm and not line.strip().startswith("Overhead"):
            dsos.append({"overhead_pct": float(mm.group(1)), "dso": mm.group(2).strip()})
            if len(dsos) >= top_n:
                break
    symbols = subprocess.run(
        [*base, "--sort", "symbol"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    top_fn: list[dict] = []
    for line in (symbols.stdout or "").splitlines():
        mm = re.match(r"^\s*([\d.]+)%\s+(\S.*)$", line)
        if not mm or line.strip().startswith("Overhead"):
            continue
        name = mm.group(2).strip()
        if name.lower() in {"shared object", "symbol"}:
            continue
        top_fn.append({"name": name, "pct": float(mm.group(1))})
        if len(top_fn) >= top_n:
            break
    has_il2cpp = any("libil2cpp" in d["dso"] for d in dsos)
    has_unity = any("libunity" in d["dso"] for d in dsos)
    return {
        "ok": True,
        "samples": samples,
        "clockid": clockid,
        "event": event,
        "dsos": dsos,
        "top": top_fn,
        "has_il2cpp": has_il2cpp,
        "has_unity": has_unity,
        "cmdline": next((ln for ln in text.splitlines() if ln.startswith("Cmdline:")), ""),
    }
