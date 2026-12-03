"""Smoke-test the LOCAL Ollama-backed planner end to end.

Usage (PowerShell):
    $env:PERF_AGENT_LLM   = "ollama"
    $env:PERF_AGENT_MODEL = "qwen2.5:7b"
    # optional: $env:PERF_AGENT_OLLAMA_HOST = "http://localhost:11434"
    python scripts\\llm_ollama_smoke.py

If the model returns a schema-valid plan you'll see its kind/hypothesis/hops.
If the model fails (bad JSON / schema), the planner falls back to the rule engine
and you'll still get a step — but `provider=` in the banner tells you which path ran.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.kernel.planner import LlmPlanner, RulePlanner  # noqa: E402
from perf_agent.models import Branch, Evidence, FactBoard, SuspiciousRange  # noqa: E402


def main() -> int:
    provider = os.environ.get("PERF_AGENT_LLM", "").lower()
    model = os.environ.get("PERF_AGENT_MODEL", "qwen2.5:7b")
    host = os.environ.get("PERF_AGENT_OLLAMA_HOST", "http://localhost:11434")
    print(f"provider={provider or '(unset)'}  model={model}  host={host}")
    if provider not in {"ollama", "local"}:
        print("!! PERF_AGENT_LLM is not 'ollama'/'local' — the planner will use the rule engine.")

    suspicious = SuspiciousRange(
        device="vivo",
        scene_segment="boss_phase2",
        pair_id="baseline_vs_current",
        baseline_session="b1",
        current_session="c1",
        consistent_across_sessions=True,
        thermal_note="",
        data_usable=True,
        triage_hint="FsProbe 粒子 148->2149 升高 → GPU 分支",
        branch=Branch.GPU,
    )
    board = FactBoard()
    evidence = [
        Evidence(
            "ev_1", "compare_wait_present", "h", "wait_present 0.00→0.00",
            {"base_wait_present_ratio": 0.0, "wait_present_ratio": 0.0},
        ),
        Evidence(
            "ev_2", "compare_gpu_stats", "h", "particles 148→2149; setpass 60→69",
            {"base_particles": 148.0, "particles": 2149.0,
             "base_setpass": 60.0, "setpass": 69.0,
             "base_gpu_read_bw_during": 33791.6, "gpu_read_bw_during": 35095.5},
        ),
    ]

    planner = LlmPlanner(suspicious, fallback=RulePlanner(suspicious))
    step = planner.plan(board, evidence)
    print("\n--- plan step ---")
    print("kind:", step.kind)
    print("tool:", step.tool)
    print("hypothesis:", step.hypothesis)
    print("expected_evidence:", step.expected_evidence)
    print("conclusion_text:", step.conclusion_text)
    print("hop_evidence:", step.hop_evidence)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
v