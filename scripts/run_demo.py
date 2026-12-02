from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.kernel.loop import run_kernel_directions
from perf_agent.models import SessionMetrics
from perf_agent.report import render_multi_report
from perf_agent.shell.pipeline import run_shell


def load_sessions(path: Path) -> tuple[list[SessionMetrics], float]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    sessions = [SessionMetrics(**row) for row in raw["sessions"]]
    return sessions, float(raw.get("frame_budget_ms", 10.83))


def main() -> int:
    fixture = ROOT / "data" / "fixtures" / "boss_room_mid.json"
    sessions, budget = load_sessions(fixture)

    shell = run_shell(sessions, frame_budget_ms=budget)
    print("=== SHELL ===")
    for n in shell.notes:
        print(" -", n)

    # B9 方向间编排：遍历所有可疑区间，每个方向独立跑内核（清空窗口再重组）。
    directions = run_kernel_directions(sessions, shell.ranges)
    if directions:
        for i, (target, kernel) in enumerate(directions, start=1):
            print(f"\n=== 方向 {i}: {target.pair_id} ({target.branch.value}) ===")
            print(" status:", kernel.status)
            print(" message:", kernel.message)
            print(" evidence:", [e.evidence_id for e in kernel.evidence])
    else:
        print("\nNo suspicious range for kernel.")

    report = render_multi_report(shell, directions)
    out = ROOT / "outputs" / "report.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(f"\nReport written: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
