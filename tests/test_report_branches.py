from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.kernel.loop import run_kernel
from perf_agent.models import Branch, SessionMetrics, SuspiciousRange
from perf_agent.report import render_report
from perf_agent.shell.pipeline import ShellResult


def _sessions(branch: Branch) -> list[SessionMetrics]:
    base = SessionMetrics(
        device="mid",
        version="baseline",
        session_id="baseline1",
        scene_segment="boss_ult",
        wait_present_ratio=0.20,
        wait_commands_ratio=0.05,
        loading_overlap_ratio=0.05,
        runnable_ratio=0.10,
        perf_script_ms=3.0,
        perf_gc_share=0.04,
        perf_measured=True,
    )
    if branch == Branch.GPU:
        cur = SessionMetrics(
            device="mid",
            version="current",
            session_id="session1",
            scene_segment="boss_ult",
            over_budget_ratio=0.40,
            wait_present_ratio=0.55,
            gpu_read_bw=220.0,
            setpass=140,
            particles=4000,
        )
    elif branch == Branch.CPU:
        cur = SessionMetrics(
            device="mid",
            version="current",
            session_id="session1",
            scene_segment="boss_ult",
            over_budget_ratio=0.40,
            wait_commands_ratio=0.50,
            perf_script_ms=8.0,
            perf_gc_share=0.20,
            perf_measured=True,
        )
    elif branch == Branch.LOADING:
        cur = SessionMetrics(
            device="mid",
            version="current",
            session_id="session1",
            scene_segment="boss_ult",
            over_budget_ratio=0.40,
            loading_overlap_ratio=0.50,
            shader_compile_ratio=0.20,
        )
    else:
        cur = SessionMetrics(
            device="mid",
            version="current",
            session_id="session1",
            scene_segment="boss_ult",
            over_budget_ratio=0.40,
            runnable_ratio=0.50,
        )
    return [base, cur]


def test_all_branches_render_without_placeholders() -> None:
    for branch in Branch:
        sessions = _sessions(branch)
        target = SuspiciousRange(
            device="mid",
            scene_segment="boss_ult",
            pair_id="baseline1_vs_session1",
            baseline_session="baseline1",
            current_session="session1",
            consistent_across_sessions=True,
            thermal_note="无降频标记",
            data_usable=True,
            triage_hint="test",
            branch=branch,
        )
        kernel = run_kernel(sessions, target)
        shell = ShellResult(aggregates=[], unusable=[], ranges=[target], notes=["test"])
        report = render_report(shell, target, kernel)
        assert "{{" not in report, f"branch={branch} still has placeholder:\n{report}"
        assert "关键数字" in report
        assert report.count("## 证据库") == 1
