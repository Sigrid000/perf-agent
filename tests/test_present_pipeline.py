from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.ingest.present_pipeline import (
    FrameSpan,
    aggregate_present_pipeline,
    classify_present_pipeline,
    match_stage_key,
    pair_frame_stages,
)
from perf_agent.kernel.tools import ReadOnlyToolkit
from perf_agent.models import Branch, SessionMetrics, SuspiciousRange
from perf_agent.shell.triage import _present_pipeline_hint, route_branch


def test_match_stage_key_variants() -> None:
    assert match_stage_key("[F] GPU completion") == "gpu_completion"
    assert match_stage_key("PendingRelease") == "pending_release"
    assert match_stage_key("QueuedBuffer #1BLAST#1") == "queued_buffer"
    assert match_stage_key("random") is None


def test_classify_pacing_gpu_queue() -> None:
    budget = 8.33
    # GPU 早完，后段等待主要在 PendingRelease（非 QueuedBuffer 主导）→ pacing
    assert classify_present_pipeline(1.0, 4.0, 1.0, budget) == "pacing"
    assert classify_present_pipeline(5.0, 0.5, 0.5, budget) == "gpu_bound"
    assert classify_present_pipeline(1.5, 0.5, 4.5, budget) == "queue_backpressure"


def test_pair_and_aggregate_medians() -> None:
    # frame @0..10ms over budget(8.33); stages at 2 / 3 / 7 ms
    frames = [FrameSpan(0, 10_000_000), FrameSpan(20_000_000, 30_000_000)]
    stages = {
        "gpu_completion": [2_000_000, 22_000_000],
        "pending_release": [3_000_000, 23_500_000],
        "queued_buffer": [7_000_000, 28_000_000],
    }
    per = pair_frame_stages(frames, stages, budget_ms=8.33)
    assert len(per) == 2
    stats = aggregate_present_pipeline(per, source="GPU completion, PendingRelease, QueuedBuffer")
    assert stats.measured
    assert stats.frames_matched == 2
    assert stats.gpu_completion_ms == 2.0
    assert stats.classification in {"pacing", "queue_backpressure", "mixed", "gpu_bound"}


def test_triage_hint_includes_pipeline_class() -> None:
    base = SessionMetrics(
        device="mid",
        version="baseline",
        session_id="baseline1",
        scene_segment="boss_ult",
        long_frame_wait_ratio=0.2,
        long_frame_wait_present_ratio=0.2,
    )
    cur = SessionMetrics(
        device="mid",
        version="current",
        session_id="session1",
        scene_segment="boss_ult",
        long_frame_wait_ratio=0.6,
        long_frame_wait_present_ratio=0.55,
        long_frame_present_normal_ratio=0.1,
        present_pipeline_measured=True,
        present_pipeline_class="pacing",
        present_gpu_completion_ms=1.2,
        present_pending_release_ms=1.0,
        present_queued_buffer_ms=3.5,
    )
    hint = _present_pipeline_hint(cur)
    assert "pacing" in hint
    branch, text = route_branch(cur, base)
    assert branch == Branch.GPU
    assert "pacing" in text


def test_compare_present_pipeline_tool() -> None:
    sessions = [
        SessionMetrics(
            device="mid",
            version="baseline",
            session_id="baseline1",
            scene_segment="boss_ult",
            present_pipeline_measured=True,
            present_pipeline_class="pacing",
            present_gpu_completion_ms=1.0,
            present_pending_release_ms=1.0,
            present_queued_buffer_ms=3.0,
            present_pipeline_frames=10,
        ),
        SessionMetrics(
            device="mid",
            version="current",
            session_id="session1",
            scene_segment="boss_ult",
            present_pipeline_measured=True,
            present_pipeline_class="gpu_bound",
            present_gpu_completion_ms=5.0,
            present_pending_release_ms=0.5,
            present_queued_buffer_ms=0.5,
            present_pipeline_frames=12,
        ),
    ]
    suspicious = SuspiciousRange(
        device="mid",
        scene_segment="boss_ult",
        pair_id="baseline1_vs_session1",
        baseline_session="baseline1",
        current_session="session1",
        consistent_across_sessions=True,
        thermal_note="",
        data_usable=True,
        triage_hint="gpu",
        branch=Branch.GPU,
    )
    toolkit = ReadOnlyToolkit(sessions, suspicious)
    ev = toolkit.compare_present_pipeline()
    assert ev.query == "compare_present_pipeline"
    assert ev.numbers["present_pipeline_measured"] == 1.0
    assert ev.numbers["present_pipeline_class"] == "gpu_bound"
    assert ev.numbers["present_gpu_completion_ms"] == 5.0
