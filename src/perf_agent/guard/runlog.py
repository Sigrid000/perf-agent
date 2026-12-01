from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any


class RunLog:
    """Append-only JSONL audit log for every model call and tool result.

    Implements the doc's "可恢复与可回放": all model calls / tool results are
    written to disk so an agent run can be replayed and debugged offline.

    Default location: ``$PERF_AGENT_RUNDIR`` (or ``outputs/runs``) + ``<run_id>.jsonl``.
    """

    def __init__(self, path: Path | str | None = None, *, run_id: str | None = None):
        if path is None:
            run_dir = Path(os.environ.get("PERF_AGENT_RUNDIR", "outputs/runs"))
            rid = run_id or time.strftime("%Y%m%d_%H%M%S")
            path = run_dir / f"{rid}.jsonl"
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seq = 0

    def event(self, kind: str, **payload: Any) -> dict[str, Any]:
        self._seq += 1
        record = {
            "seq": self._seq,
            "ts": round(time.time(), 3),
            "kind": kind,
            **payload,
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        return record

    # Convenience wrappers -------------------------------------------------
    def plan(self, kind: str, tool: str | None = None, **extra: Any) -> dict[str, Any]:
        return self.event("plan", plan_kind=kind, tool=tool, **extra)

    def tool(self, name: str, evidence_id: str, summary: str = "") -> dict[str, Any]:
        return self.event("tool", tool=name, evidence_id=evidence_id, summary=summary)

    def llm(
        self,
        prompt_hash: str,
        *,
        ok: bool,
        raw: str = "",
        error: str | None = None,
    ) -> dict[str, Any]:
        return self.event(
            "llm",
            prompt_hash=prompt_hash,
            ok=ok,
            raw=raw[:4000],
            error=error,
        )

    def conclusion(
        self, status: str, *, rounds: int, message: str = ""
    ) -> dict[str, Any]:
        return self.event("conclusion", status=status, rounds=rounds, message=message[:2000])
