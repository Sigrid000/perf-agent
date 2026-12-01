from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pytest  # noqa: E402

from perf_agent.llm.context import ContextBudget, build_context, sub_agent_context  # noqa: E402
from perf_agent.llm.schema import (  # noqa: E402
    SchemaError,
    parse_and_validate,
    validate_plan,
)
from perf_agent.models import (  # noqa: E402
    Branch,
    Evidence,
    FactBoard,
    FactItem,
    SuspiciousRange,
)

ALLOWED = {"compare_gpu_stats", "compare_script_gc", "compare_wait_present"}


def test_valid_tool_step():
    out = validate_plan(
        {"kind": "tool", "tool": "compare_gpu_stats", "hypothesis": "h"},
        ALLOWED,
    )
    assert out["kind"] == "tool" and out["tool"] == "compare_gpu_stats"


def test_unknown_key_rejected():
    with pytest.raises(SchemaError):
        validate_plan({"kind": "tool", "tool": "compare_gpu_stats", "extra": 1}, ALLOWED)


def test_disallowed_tool_rejected():
    with pytest.raises(SchemaError):
        validate_plan({"kind": "tool", "tool": "drop_tables"}, ALLOWED)


def test_conclusion_requires_valid_hops():
    with pytest.raises(SchemaError):
        validate_plan({"kind": "draw_conclusion", "conclusion_text": "x"}, ALLOWED)
    with pytest.raises(SchemaError):
        validate_plan(
            {
                "kind": "draw_conclusion",
                "conclusion_text": "x",
                "hop_evidence": [["label", "not_an_id"]],
            },
            ALLOWED,
        )
    ok = validate_plan(
        {
            "kind": "draw_conclusion",
            "conclusion_text": "x",
            "hop_evidence": [["超预算帧", "ev_1"]],
        },
        ALLOWED,
    )
    assert ok["hop_evidence"] == [["超预算帧", "ev_1"]]


def test_parse_and_validate_extracts_json():
    text = 'sure, here you go:\n{"kind":"ask_human","conclusion_text":"need info"}\nthanks'
    out = parse_and_validate(text, ALLOWED)
    assert out["kind"] == "ask_human"


def _suspicious() -> SuspiciousRange:
    return SuspiciousRange(
        device="vivo",
        scene_segment="boss_fight",
        pair_id="b_vs_c",
        baseline_session="b",
        current_session="c",
        consistent_across_sessions=True,
        thermal_note="",
        data_usable=True,
        triage_hint="粒子升高 → GPU",
        branch=Branch.GPU,
    )


def test_build_context_fixed_order_and_budget():
    board = FactBoard(
        confirmed=[FactItem(text="GPU 受限", evidence_ids=["ev_1"])],
        excluded=[FactItem(text="GC 未解释", evidence_ids=["ev_2"])],
    )
    evidence = [
        Evidence(
            evidence_id=f"ev_{i}",
            query="compare_gpu_stats",
            trace_hash="h",
            summary="s" * 200,
            numbers={"gpu_busy": float(i)},
        )
        for i in range(1, 30)
    ]
    budget = ContextBudget(max_chars=900)
    text = build_context(
        _suspicious(), "MANUAL BODY", board, evidence, ["compare_gpu_stats"], budget=budget
    )
    assert "## TASK" in text and "## EVIDENCE" in text and "## CONTRACT" in text
    assert "compare_gpu_stats" in text
    assert len(text) <= budget.max_chars


def test_sub_agent_only_gets_its_slice():
    evidence = [
        Evidence("ev_1", "compare_gpu_stats", "h", "gpu", {}),
        Evidence("ev_2", "compare_script_gc", "h", "gc", {}),
    ]
    text = sub_agent_context(
        Branch.GPU, "MANUAL", evidence, focus_queries=["compare_gpu_stats"]
    )
    assert "compare_gpu_stats" in text
    assert "compare_script_gc" not in text


def test_tool_args_roundtrip():
    out = validate_plan(
        {"kind": "tool", "tool": "compare_gpu_stats", "args": {"limit": 3}},
        ALLOWED,
    )
    assert out["args"] == {"limit": 3}


def test_tool_args_reject_nested():
    with pytest.raises(SchemaError):
        validate_plan(
            {"kind": "tool", "tool": "compare_gpu_stats", "args": {"x": {"y": 1}}},
            ALLOWED,
        )


def test_facts_roundtrip_and_reject_bad_op():
    out = validate_plan(
        {
            "kind": "tool",
            "tool": "compare_gpu_stats",
            "facts": [{"op": "confirm", "text": "dc 翻倍", "evidence_ids": ["ev_1"]}],
        },
        ALLOWED,
    )
    assert out["facts"][0]["op"] == "confirm"
    with pytest.raises(SchemaError):
        validate_plan(
            {
                "kind": "tool",
                "tool": "compare_gpu_stats",
                "facts": [{"op": "bogus", "text": "x"}],
            },
            ALLOWED,
        )


def test_claims_present_wait_boolean():
    out = validate_plan(
        {
            "kind": "draw_conclusion",
            "conclusion_text": "x",
            "hop_evidence": [["a", "ev_1"]],
            "claims_present_wait": False,
        },
        ALLOWED,
    )
    assert out["claims_present_wait"] is False
    with pytest.raises(SchemaError):
        validate_plan(
            {
                "kind": "draw_conclusion",
                "conclusion_text": "x",
                "hop_evidence": [["a", "ev_1"]],
                "claims_present_wait": "no",
            },
            ALLOWED,
        )
