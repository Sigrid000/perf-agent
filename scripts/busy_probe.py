"""Quick probe: read each session's existing Streamline CSV and print GPU Busy estimate.

Busy ≈ GPU_ACTIVE cycles / total cycles (the field we just added). No new capture needed —
the active_cycles / cycles columns are already in the exported streamline_timeline.csv.

Usage:
    python scripts\\busy_probe.py
    python scripts\\busy_probe.py vivo_current   # optional name filter (substring)
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.ingest.streamline import find_streamline_csv, parse_streamline_csv  # noqa: E402


def main(argv: list[str]) -> int:
    filt = argv[1].lower() if len(argv) > 1 else ""
    sessions = ROOT / "data" / "sessions"
    if not sessions.is_dir():
        print(f"no sessions dir: {sessions}")
        return 1

    rows = []
    for d in sorted(p for p in sessions.iterdir() if p.is_dir()):
        if filt and filt not in d.name.lower():
            continue
        csv_path = find_streamline_csv(d)
        if not csv_path:
            continue
        data = parse_streamline_csv(csv_path)
        if not data.get("ok"):
            print(f"{d.name}: parse failed ({data.get('error')})")
            continue
        rows.append(
            (
                d.name,
                data.get("busy_est_pct", 0.0),
                data.get("utilization", 0.0),
                data.get("active_cycles", 0.0),
                data.get("cycles", 0.0),
                data.get("fragments", 0.0),
                data.get("freq_min", 0.0),
            )
        )

    if not rows:
        print("no streamline CSV found under data/sessions")
        return 0

    print(f"{'session':<44} {'busy≈':>7} {'util':>6} {'active':>14} {'cycles':>14} {'frag':>10} {'freq_min':>12}")
    for name, busy, util, act, cyc, frag, fmin in rows:
        print(f"{name:<44} {busy:>6.1f}% {util:>5.1f}% {act:>14.0f} {cyc:>14.0f} {frag:>10.0f} {fmin:>12.0f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
