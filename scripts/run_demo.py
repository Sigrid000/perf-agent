from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.kernel.loop import run_kernel
from perf_agent.models import SessionMetrics
from perf_agent.report import render_report
from perf_agent.shell.pipeline import run_shell


def load_sessions(path: Path) -> tuple[list[SessionMetrics], float]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    sessions = [SessionMetrics(**row) for row in raw["sessions"]]
    return sessions, float(raw.get("frame_budget_ms", 21.66))


def main() -> int:
    fixture = ROOT / "data" / "fixtures" / "boss_room_mid.json"
    sessions, budget = load_sessions(fixture)

    shell = run_shell(sessions, frame_budget_ms=budget)
    print("=== SHELL ===")
    for n in shell.notes:
        print(" -", n)

    kernel = None
    target = shell.ranges[0] if shell.ranges else None
    if target:
        print(f"\n=== KERNEL on {target.pair_id} ({target.branch.value}) ===")
        kernel = run_kernel(sessions, target)
        print(" status:", kernel.status)
        print(" message:", kernel.message)
        print(" evidence:", [e.evidence_id for e in kernel.evidence])
    else:
        print("\nNo suspicious range for kernel.")

    report = render_report(shell, target, kernel)
    out = ROOT / "outputs" / "report.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(f"\nReport written: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
