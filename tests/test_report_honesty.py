"""口径诚实：Busy 缺 utilization 不可判；覆盖≠时间；checkpoint 保留 evidence_ids。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.kernel.loop import (  # noqa: E402
    _fact_from_ckpt,
    _fact_to_ckpt,
    _restore_board,
    _save_checkpoint,
)
from perf_agent.kernel.planner import LlmPlanner, RulePlanner  # noqa: E402
from perf_agent.models import (  # noqa: E402
    Branch,
    Evidence,
    FactBoard,
    FactItem,
    SessionMetrics,
    SuspiciousRange,
)
from perf_agent.report import _render_evidence_numbers, render_report  # noqa: E402
from perf_agent.shell.compare import aggregate_usable  # noqa: E402
from perf_agent.shell.pipeline import ShellResult  # noqa: E402


def _suspicious() -> SuspiciousRange:
    return SuspiciousRange(
        device="mid",
        scene_segment="explore",
        pair_id="b_vs_c",
        baseline_session="b",
        current_session="c",
        consistent_across_sessions=True,
        thermal_note="",
        data_usable=True,
        triage_hint="dc up",
        branch=Branch.GPU,
    )


def test_report_skips_busy_when_utilization_missing():
    ev = Evidence(
        evidence_id="ev_3",
        query="compare_gpu_stats",
        trace_hash="h",
        summary="x",
        numbers={
            "base_gpu_busy_avg_during": 100.0,
            "gpu_busy_avg_during": 100.0,
            "gpu_busy_assertable": 0.0,
            "gpu_fill_missing": "utilization,fragments",
            "base_dc": 200.0,
            "dc": 500.0,
        },
    )
    lines = _render_evidence_numbers([ev])
    busy = [ln for ln in lines if "GPU Busy" in ln]
    assert busy and "不可判" in busy[0]
    assert any("Draw Calls" in ln for ln in lines)


def test_report_marks_gpu_wait_unknown():
    ev = Evidence(
        evidence_id="ev_5",
        query="compare_long_frame_wait",
        trace_hash="h",
        summary="x",
        numbers={
            "base_long_frame_wait_ratio": 0.4,
            "long_frame_wait_ratio": 0.5,
            "base_long_frame_wait_gpu_ratio": 0.0,
            "long_frame_wait_gpu_ratio": 0.0,
            "long_frame_wait_gpu_known": 0.0,
            "base_long_frame_wait_present_ratio": 0.9,
            "long_frame_wait_present_ratio": 0.88,
        },
    )
    lines = _render_evidence_numbers([ev])
    gpu_lines = [ln for ln in lines if "等 GPU" in ln]
    assert gpu_lines and "不可判" in gpu_lines[0]


def test_aggregate_busy_cell_not_assertable():
    sessions = [
        SessionMetrics(
            device="mid",
            version="current",
            session_id="c1",
            scene_segment="explore",
            usable=True,
            gpu_busy_avg_during=100.0,
            gpu_fill_missing="utilization,fragments",
        ),
        SessionMetrics(
            device="mid",
            version="current",
            session_id="c2",
            scene_segment="explore",
            usable=True,
            gpu_busy_avg_during=97.0,
            gpu_fill_missing="utilization",
        ),
    ]
    aggs = aggregate_usable(sessions)
    assert len(aggs) == 1
    assert aggs[0].gpu_busy_assertable is False
    shell = ShellResult(
        aggregates=aggs, unusable=[], ranges=[], notes=[], function_diffs=[]
    )
    md = render_report(shell, None, None)
    assert "| 不可判 |" in md or "不可判 |" in md


def test_planner_wording_uses_coverage_not_time():
    rule = RulePlanner(_suspicious())
    rule._phase = 6
    board = FactBoard(
        excluded=[FactItem(text="脚本未升高", evidence_ids=["ev_2"])],
    )
    evidence = [
        Evidence("ev_1", "compare_wait_present", "h", "", {"wait_present_ratio": 0.0}),
        Evidence(
            "ev_2",
            "compare_perf_frames",
            "h",
            "",
            {
                "perf_measured": 1.0,
                "perf_script_share": 0.0,
                "base_perf_script_share": 0.0,
                "perf_gc_share": 0.0,
                "base_perf_gc_share": 0.0,
                "perf_symbol_coverage": 0.13,
                "perf_top_diff": "[]",
            },
        ),
        Evidence(
            "ev_3",
            "compare_gpu_stats",
            "h",
            "",
            {"base_dc": 248.0, "dc": 505.0, "gpu_fill_missing": "utilization"},
        ),
        Evidence("ev_4", "spot_check_other_sessions", "h", "", {"spot_consistent": 1.0}),
        Evidence(
            "ev_5",
            "compare_long_frame_wait",
            "h",
            "",
            {
                "long_frame_wait_ratio": 0.52,
                "long_frame_wait_present_ratio": 0.88,
                "long_frame_wait_gpu_ratio": 0.0,
                "long_frame_wait_gpu_known": 0.0,
            },
        ),
        Evidence(
            "ev_6",
            "compare_present_pipeline",
            "h",
            "",
            {
                "present_pipeline_measured": 1.0,
                "present_pipeline_class": "pacing",
                "present_gpu_completion_ms": 4.2,
                "present_pending_release_ms": 10.6,
                "present_queued_buffer_ms": 0.0,
            },
        ),
    ]
    step = rule.plan(board, evidence)
    assert step.kind == "draw_conclusion"
    text = step.conclusion_text or ""
    assert "时间落在呈现" not in text
    assert "覆盖" in text
    assert "不可判" in text


def test_llm_planner_phase_proxies_fallback():
    rule = RulePlanner(_suspicious())
    llm = LlmPlanner(_suspicious(), fallback=rule)
    llm._phase = 4
    assert rule._phase == 4
    assert llm._phase == 4


def test_checkpoint_preserves_evidence_ids(tmp_path: Path):
    board = FactBoard(
        confirmed=[FactItem(text="dc up", evidence_ids=["ev_3"])],
        excluded=[FactItem(text="script flat", evidence_ids=["ev_2"])],
    )
    evidence = [
        Evidence("ev_2", "compare_perf_frames", "h", "s", {}),
        Evidence("ev_3", "compare_gpu_stats", "h", "s", {}),
    ]
    _save_checkpoint(
        tmp_path,
        7,
        board,
        evidence,
        phase=6,
        suspicious=_suspicious(),
        status="concluded",
        message="done",
    )
    raw = json.loads((tmp_path / "round_007.json").read_text(encoding="utf-8"))
    assert raw["status"] == "concluded"
    assert raw["phase"] == 6
    assert raw["board"]["confirmed"][0]["evidence_ids"] == ["ev_3"]
    restored = _restore_board(raw)
    assert restored.confirmed[0].evidence_ids == ["ev_3"]


def test_fact_ckpt_compat_with_legacy_string():
    item = _fact_from_ckpt("旧格式纯字符串")
    assert item.text == "旧格式纯字符串"
    assert item.evidence_ids == []
    roundtrip = _fact_from_ckpt(_fact_to_ckpt(FactItem(text="a", evidence_ids=["ev_1"])))
    assert roundtrip.evidence_ids == ["ev_1"]
