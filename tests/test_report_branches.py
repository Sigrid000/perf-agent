from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.kernel.loop import run_kernel, run_kernel_directions
from perf_agent.models import Branch, SessionMetrics, SuspiciousRange
from perf_agent.report import render_report, render_multi_report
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
            gpu_read_bw_during=220.0,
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


def test_multi_direction_isolation_and_report() -> None:
    """B9: 多个方向顺序跑，方向之间状态隔离；报告各自渲染各自的板与证据。"""
    sessions = _sessions(Branch.GPU)  # baseline1 + session1
    gpu_target = SuspiciousRange(
        device="mid",
        scene_segment="boss_ult",
        pair_id="gpu_b_vs_c",
        baseline_session="baseline1",
        current_session="session1",
        consistent_across_sessions=True,
        thermal_note="无降频标记",
        data_usable=True,
        triage_hint="gpu",
        branch=Branch.GPU,
    )
    cpu_target = SuspiciousRange(
        device="mid",
        scene_segment="boss_ult",
        pair_id="cpu_b_vs_c",
        baseline_session="baseline1",
        current_session="session1",
        consistent_across_sessions=True,
        thermal_note="无降频标记",
        data_usable=True,
        triage_hint="cpu",
        branch=Branch.CPU,
    )
    directions = run_kernel_directions(sessions, [gpu_target, cpu_target])
    assert len(directions) == 2
    assert {rng.pair_id for rng, _ in directions} == {"gpu_b_vs_c", "cpu_b_vs_c"}

    shell = ShellResult(aggregates=[], unusable=[], ranges=[gpu_target, cpu_target], notes=["x"])
    report = render_multi_report(shell, directions)
    assert report.count("## 证据库") == 2
    assert "gpu_b_vs_c" in report and "cpu_b_vs_c" in report

    # Direction isolation: each direction's section references only its own pair_id.
    gpu_pos = report.index("方向 1")
    cpu_pos = report.index("方向 2")
    gpu_section = report[gpu_pos:cpu_pos]
    cpu_section = report[cpu_pos:]
    assert "gpu_b_vs_c" in gpu_section
    assert "cpu_b_vs_c" not in gpu_section
    assert "cpu_b_vs_c" in cpu_section
    assert "gpu_b_vs_c" not in cpu_section
