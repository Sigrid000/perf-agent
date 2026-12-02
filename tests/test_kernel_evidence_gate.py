from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.kernel.loop import _apply_llm_facts, _validate_conclusion  # noqa: E402
from perf_agent.kernel.planner import PlanStep  # noqa: E402
from perf_agent.models import Branch, Evidence, FactBoard  # noqa: E402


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
            "base_gpu_read_bw": 33791.6,
            "gpu_read_bw": 35095.5,
            "base_gpu_busy": 0.0,
            "gpu_busy": 0.0,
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
