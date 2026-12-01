from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pytest  # noqa: E402

from perf_agent.guard.evidence_store import EvidenceStore  # noqa: E402
from perf_agent.guard.runlog import RunLog  # noqa: E402
from perf_agent.guard.sandbox import (  # noqa: E402
    ReadOnlySandbox,
    SandboxViolation,
)
from perf_agent.models import Evidence  # noqa: E402


class _FakeToolkit:
    def __init__(self) -> None:
        self.evidence: list[Evidence] = []

    def dispatch(self, name: str, args: dict | None = None) -> Evidence:
        ev = Evidence(
            evidence_id=f"ev_{len(self.evidence) + 1}",
            query=name,
            trace_hash="deadbeef",
            summary=f"called {name}",
            numbers={"x": 1.0},
        )
        self.evidence.append(ev)
        return ev


def test_sandbox_allows_readonly_and_blocks_unknown():
    sandbox = ReadOnlySandbox(_FakeToolkit())
    ev = sandbox.dispatch("compare_gpu_stats")
    assert ev.query == "compare_gpu_stats"
    with pytest.raises(SandboxViolation):
        sandbox.dispatch("drop_tables")


def test_runlog_appends_jsonl(tmp_path: Path):
    log = RunLog(tmp_path / "run.jsonl")
    log.plan("tool", "compare_gpu_stats", round=1)
    log.tool("compare_gpu_stats", "ev_1", "summary")
    lines = [json.loads(x) for x in log.path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2
    assert lines[0]["kind"] == "plan" and lines[0]["tool"] == "compare_gpu_stats"
    assert lines[1]["kind"] == "tool" and lines[1]["evidence_id"] == "ev_1"


def test_evidence_store_roundtrip_and_verify(tmp_path: Path):
    store = EvidenceStore(tmp_path / "evidence.jsonl")
    ev = Evidence(
        evidence_id="ev_1",
        query="compare_wait_present",
        trace_hash="abc123",
        summary="ok",
        numbers={"wait_present_ratio": 0.5},
    )
    store.append(ev)
    loaded = store.all()
    assert len(loaded) == 1
    assert loaded[0].evidence_id == "ev_1"
    assert loaded[0].numbers["wait_present_ratio"] == 0.5
    assert store.by_id()["ev_1"].query == "compare_wait_present"
    ok, problems = store.verify()
    assert ok and not problems
