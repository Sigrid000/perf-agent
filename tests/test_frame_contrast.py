from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.frame_contrast import build_frame_contrast  # noqa: E402
from perf_agent.kernel.tools import ReadOnlyToolkit  # noqa: E402
from perf_agent.llm.context import build_context  # noqa: E402
from perf_agent.models import (  # noqa: E402
    Branch,
    FactBoard,
    KernelResult,
    SessionMetrics,
    SuspiciousRange,
)
from perf_agent.report import render_report  # noqa: E402
from perf_agent.shell.pipeline import ShellResult  # noqa: E402


def _frame(seq: int, dur: float, over: bool, samples: int, top: list[dict]) -> dict:
    return {
        "frame_seq": seq,
        "dur_ms": dur,
        "over_budget": over,
        "samples": samples,
        "ms_reported": True,
        "top": top,
    }


def _frames() -> list[dict]:
    hot = [{"name": "GPU::Draw", "key": "GPU::Draw", "samples": 20, "share": 0.8, "ms": 32.0}]
    return [
        _frame(10, 40.0, True, 25, hot),
        _frame(11, 35.0, True, 25, hot),
        _frame(12, 30.0, True, 20, hot),
        _frame(13, 28.0, True, 20, hot),  # 第 4 个长帧，不应被选（只取最长 3 个）
        _frame(
            20, 12.0, False, 30,
            [{"name": "GPU::Draw", "key": "GPU::Draw", "samples": 2, "share": 0.0667, "ms": 0.8}],
        ),
    ]


def _sessions() -> list[SessionMetrics]:
    base = SessionMetrics(
        device="mid", version="baseline", session_id="baseline1",
        scene_segment="boss_ult", perf_measured=True,
    )
    cur = SessionMetrics(
        device="mid", version="current", session_id="session1",
        scene_segment="boss_ult", over_budget_ratio=0.4, perf_measured=True,
        perf_frames=_frames(),
    )
    return [base, cur]


def _suspicious() -> SuspiciousRange:
    return SuspiciousRange(
        device="mid", scene_segment="boss_ult", pair_id="baseline1_vs_session1",
        baseline_session="baseline1", current_session="session1",
        consistent_across_sessions=True, thermal_note="", data_usable=True,
        triage_hint="test", branch=Branch.GPU,
    )


def test_build_frame_contrast_picks_3_long_and_1_clean():
    contrast = build_frame_contrast(_frames())
    assert contrast is not None
    seqs = [f["frame_seq"] for f in contrast["frames"]]
    # 3 个最长长帧 + 1 个干净帧；第 4 个长帧(13)被排除
    assert seqs == [10, 11, 12, 20]
    assert contrast["clean"]["frame_seq"] == 20
    assert "GPU::Draw" in contrast["table"]
    assert "逐帧" not in contrast["table"]  # 表体只含矩阵，不带标题
    # 长帧里该函数 80%，干净帧里 7%（对照点）
    assert "80%" in contrast["table"] and "7%" in contrast["table"]


def test_build_frame_contrast_none_without_frames():
    assert build_frame_contrast([]) is None
    assert build_frame_contrast(None) is None


def test_compare_perf_frames_attaches_contrast_and_injects_context_and_report():
    suspicious = _suspicious()
    toolkit = ReadOnlyToolkit(_sessions(), suspicious)
    ev = toolkit.compare_perf_frames()
    assert "frame_contrast_table" in ev.numbers
    assert "GPU::Draw" in str(ev.numbers["frame_contrast_table"])

    # 上下文注入
    ctx = build_context(suspicious, "MANUAL", FactBoard(), toolkit.evidence, ["compare_perf_frames"])
    assert "逐帧对照" in ctx
    assert "GPU::Draw" in ctx

    # 报告注入
    kernel = KernelResult(
        status="concluded", fact_board=FactBoard(), evidence=toolkit.evidence,
        chain=None, message="ok",
    )
    shell = ShellResult(aggregates=[], unusable=[], ranges=[suspicious], notes=["test"])
    report = render_report(shell, suspicious, kernel)
    assert "逐帧对照（B6" in report
    assert "GPU::Draw" in report
