from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.kernel.loop import (  # noqa: E402
    _apply_llm_facts,
    _spot_check_blocks_conclusion,
    _validate_conclusion,
    run_kernel,
)
from perf_agent.kernel.planner import PlanStep  # noqa: E402
from perf_agent.models import Branch, Evidence, FactBoard, SessionMetrics, SuspiciousRange  # noqa: E402


class _FakeToolkit:
    def __init__(self, evidence: list[Evidence]):
        self.evidence = evidence


def _ev(eid: str, query: str, numbers: dict) -> Evidence:
    return Evidence(evidence_id=eid, query=query, trace_hash="x", summary="", numbers=numbers)


def _gpu_stats_ev(eid: str = "ev_3") -> Evidence:
    return _ev(
        eid,
        "compare_gpu_stats",
        {
            "base_particles": 148.0,
            "particles": 2149.0,
            "base_setpass": 60.0,
            "setpass": 69.0,
            "base_gpu_read_bw_during": 33791.6,
            "gpu_read_bw_during": 35095.5,
            "base_gpu_busy_avg_during": 0.0,
            "gpu_busy_avg_during": 0.0,
        },
    )


def test_rejects_wait_gpu_claim_when_wait_present_is_zero():
    """The observed bug: '主线程等待 GPU' backed by wait_present_ratio=0 must be rejected."""
    wait_ev = _ev("ev_1", "compare_wait_present", {"wait_present_ratio": 0.0, "base_wait_present_ratio": 0.0})
    toolkit = _FakeToolkit([wait_ev, _gpu_stats_ev()])
    step = PlanStep(
        kind="draw_conclusion",
        conclusion_text="该段掉帧：主线程等待 GPU；GPU 读带宽/SetPass/粒子高于基线。",
        hop_evidence=[("主线程 WaitForPresent", "ev_1"), ("GPU 带宽/SetPass/粒子升高", "ev_3")],
    )
    ok, reason = _validate_conclusion(step, toolkit, FactBoard(), Branch.GPU)
    assert ok is False
    assert ("自相矛盾" in reason) or ("证据不足" in reason)


def test_accepts_wait_gpu_claim_when_wait_present_is_high():
    wait_ev = _ev("ev_1", "compare_wait_present", {"wait_present_ratio": 0.52, "base_wait_present_ratio": 0.10})
    toolkit = _FakeToolkit([wait_ev, _gpu_stats_ev()])
    step = PlanStep(
        kind="draw_conclusion",
        conclusion_text="该段掉帧：主线程等待 GPU；GPU 带宽/粒子高于基线。",
        hop_evidence=[("主线程 WaitForPresent", "ev_1"), ("GPU 带宽/SetPass/粒子升高", "ev_3")],
    )
    ok, _ = _validate_conclusion(step, toolkit, FactBoard(), Branch.GPU)
    assert ok is True


def test_accepts_gpu_load_conclusion_without_present_claim():
    """If the conclusion does NOT claim waiting-on-GPU, supported GPU counters suffice."""
    wait_ev = _ev("ev_1", "compare_wait_present", {"wait_present_ratio": 0.0, "base_wait_present_ratio": 0.0})
    toolkit = _FakeToolkit([wait_ev, _gpu_stats_ev()])
    step = PlanStep(
        kind="draw_conclusion",
        conclusion_text="GPU 侧负载（粒子/SetPass/带宽）相对基线升高。",
        hop_evidence=[("GPU 带宽/SetPass/粒子升高", "ev_3")],
    )
    ok, _ = _validate_conclusion(step, toolkit, FactBoard(), Branch.GPU)
    assert ok is True


def test_rejects_when_branch_primary_signal_unsupported():
    """GPU branch but no wait_present and no GPU-counter rise => insufficient evidence."""
    wait_ev = _ev("ev_1", "compare_wait_present", {"wait_present_ratio": 0.0, "base_wait_present_ratio": 0.0})
    flat_gpu = _ev(
        "ev_3",
        "compare_gpu_stats",
        {"base_particles": 100.0, "particles": 100.0, "base_setpass": 60.0, "setpass": 60.0},
    )
    toolkit = _FakeToolkit([wait_ev, flat_gpu])
    step = PlanStep(
        kind="draw_conclusion",
        conclusion_text="GPU 负载升高。",
        hop_evidence=[("GPU 粒子升高", "ev_3")],
    )
    ok, reason = _validate_conclusion(step, toolkit, FactBoard(), Branch.GPU)
    assert ok is False
    assert "证据不足" in reason


def test_negated_marker_mention_is_not_a_present_wait_claim():
    """提到 WaitForPresent 但语义是否定（marker 缺失/不能据此判定）时，不应被当成声称等待。"""
    wait_ev = _ev("ev_1", "compare_wait_present", {"wait_present_ratio": 0.0, "base_wait_present_ratio": 0.0})
    toolkit = _FakeToolkit([wait_ev, _gpu_stats_ev()])
    step = PlanStep(
        kind="draw_conclusion",
        conclusion_text="WaitForPresent marker 缺失，不能据此判定是否等呈现；GPU 填充/粒子负载升高。",
        hop_evidence=[("WaitForPresent marker 缺失不可判", "ev_1"), ("GPU 带宽/SetPass/粒子升高", "ev_3")],
    )
    ok, _ = _validate_conclusion(step, toolkit, FactBoard(), Branch.GPU)
    assert ok is True


def test_structured_claims_flag_overrides_keyword():
    """claims_present_wait=False 明确表示不主张等待，即便文本出现 WaitForPresent。"""
    wait_ev = _ev("ev_1", "compare_wait_present", {"wait_present_ratio": 0.0, "base_wait_present_ratio": 0.0})
    toolkit = _FakeToolkit([wait_ev, _gpu_stats_ev()])
    step = PlanStep(
        kind="draw_conclusion",
        conclusion_text="WaitForPresent 相关说法见证据；结论为 GPU 填充负载升高。",
        hop_evidence=[("GPU 带宽/SetPass/粒子升高", "ev_3")],
        claims_present_wait=False,
    )
    ok, _ = _validate_conclusion(step, toolkit, FactBoard(), Branch.GPU)
    assert ok is True


def test_cpu_conclusion_mentioning_waitpresent_exclusion_is_accepted():
    """CPU 结论里『已对照 WaitPresent 排除纯 GPU』是把 WaitPresent 当反证，不应判为声称等待。"""
    wait_cmd = _ev(
        "ev_1", "compare_wait_commands",
        {"wait_commands_ratio": 0.52, "base_wait_commands_ratio": 0.08},
    )
    toolkit = _FakeToolkit([wait_cmd])
    step = PlanStep(
        kind="draw_conclusion",
        conclusion_text="CPU 分支：WaitForCommands 高，已对照 WaitPresent 排除纯 GPU。",
        hop_evidence=[("WaitForCommands", "ev_1")],
    )
    ok, _ = _validate_conclusion(step, toolkit, FactBoard(), Branch.CPU)
    assert ok is True


def test_apply_llm_facts_drops_zero_evidence_confirm_and_exclude():
    """confirm/exclude 零有效证据 = 无效断言，直接丢弃；pending 允许无证据。"""
    evidence = [_ev("ev_1", "compare_wait_present", {"wait_present_ratio": 0.5})]
    board = FactBoard()
    facts = [
        {"op": "confirm", "text": "无证据的确认", "evidence_ids": []},
        {"op": "confirm", "text": "全是假编号的确认", "evidence_ids": ["ev_999"]},
        {"op": "exclude", "text": "无证据的排除", "evidence_ids": []},
        {"op": "confirm", "text": "有证据的确认", "evidence_ids": ["ev_1"]},
        {"op": "pending", "text": "允许无证据的假设", "evidence_ids": []},
    ]
    _apply_llm_facts(board, facts, evidence)

    assert [f.text for f in board.confirmed] == ["有证据的确认"]
    assert board.confirmed[0].evidence_ids == ["ev_1"]
    assert board.excluded == []
    assert [f.text for f in board.pending] == ["允许无证据的假设"]


def test_spot_check_skip_does_not_block():
    skipped = _ev(
        "ev_9",
        "spot_check_other_sessions",
        {"spot_consistent": 1.0, "spot_skipped": 1.0},
    )
    blocked, _ = _spot_check_blocks_conclusion([skipped])
    assert blocked is False


def test_spot_check_inconsistent_blocks():
    bad = _ev(
        "ev_9",
        "spot_check_other_sessions",
        {"spot_consistent": 0.0, "spot_skipped": 0.0, "m_session2": 0.1},
    )
    blocked, reason = _spot_check_blocks_conclusion([bad])
    assert blocked is True
    assert "定点验证" in reason


def test_run_kernel_forces_spot_check_even_on_cpu_branch():
    """CPU 规则规划器原先不调定点验证；结论前应由代码强制补跑。"""
    base = SessionMetrics(
        device="mid",
        version="baseline",
        session_id="baseline1",
        scene_segment="boss_ult",
        wait_commands_ratio=0.05,
        wait_present_ratio=0.10,
        perf_measured=True,
        perf_script_ms=2.0,
        perf_gc_share=0.03,
    )
    cur = SessionMetrics(
        device="mid",
        version="current",
        session_id="session1",
        scene_segment="boss_ult",
        over_budget_ratio=0.40,
        wait_commands_ratio=0.55,
        wait_present_ratio=0.10,
        perf_measured=True,
        perf_script_ms=9.0,
        perf_gc_share=0.18,
        physics_ms=2.0,
    )
    # 另两局同向，强制定点应通过。
    peer = SessionMetrics(
        device="mid",
        version="current",
        session_id="session2",
        scene_segment="boss_ult",
        usable=True,
        wait_commands_ratio=0.48,
    )
    target = SuspiciousRange(
        device="mid",
        scene_segment="boss_ult",
        pair_id="baseline1_vs_session1",
        baseline_session="baseline1",
        current_session="session1",
        consistent_across_sessions=True,
        thermal_note="无",
        data_usable=True,
        triage_hint="cpu",
        branch=Branch.CPU,
    )
    result = run_kernel([base, cur, peer], target)
    spot = [e for e in result.evidence if e.query == "spot_check_other_sessions"]
    assert spot, "结论前应强制落一条定点验证证据"
    assert float(spot[-1].numbers.get("spot_skipped", 1)) < 1.0
    assert float(spot[-1].numbers.get("spot_consistent", 0)) >= 1.0
    assert result.status == "concluded"
