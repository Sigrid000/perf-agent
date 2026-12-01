from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from perf_agent.models import Evidence


class EvidenceStore:
    """Durable, replayable evidence library.

    Every Evidence produced by a tool call is appended to a JSONL file, keyed by
    (evidence_id, trace_hash). This underpins the doc's "证据库 / 可追溯" goal:
    report numbers can always be traced back to a concrete, stored query result.
    """

    def __init__(self, path: Path | str = "outputs/evidence.jsonl"):
        self.path = Path(path)

    def append(self, ev: Evidence) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record: dict[str, Any] = {
            "evidence_id": ev.evidence_id,
            "query": ev.query,
            "trace_hash": ev.trace_hash,
            "summary": ev.summary,
            "numbers": ev.numbers,
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    def extend(self, evidence: list[Evidence]) -> int:
        for ev in evidence:
            self.append(ev)
        return len(evidence)

    def all(self) -> list[Evidence]:
        if not self.path.exists():
            return []
        out: list[Evidence] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            out.append(
                Evidence(
                    evidence_id=str(rec.get("evidence_id", "")),
                    query=str(rec.get("query", "")),
                    trace_hash=str(rec.get("trace_hash", "")),
                    summary=str(rec.get("summary", "")),
                    numbers=dict(rec.get("numbers", {}) or {}),
                )
            )
        return out

    def by_id(self) -> dict[str, Evidence]:
        return {ev.evidence_id: ev for ev in self.all()}

    def __len__(self) -> int:
        return len(self.all())

    def verify(self) -> tuple[bool, list[str]]:
        """Every stored evidence must carry a trace_hash (traceability check)."""
        problems = [ev.evidence_id for ev in self.all() if not ev.trace_hash]
        return (not problems, problems)
