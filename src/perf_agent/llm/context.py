from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

# Appendix B: the agent context is a *curated* view, never the raw data dump.
# Sections are always assembled in a fixed order so the model sees a stable shape.
_SECTION_ORDER = (
    "TASK",
    "MANUAL",
    "FACT_BOARD",
    "EVIDENCE",
    "TOOLS",
    "CONTRACT",
)


@dataclass
class ContextBudget:
    max_chars: int = 6000
    max_evidence: int = 12
    max_manual_chars: int = 2600


def _clip(text: str, n: int) -> str:
    text = (text or "").strip()
    if n <= 0 or len(text) <= n:
        return text
    return text[: max(0, n - 1)].rstrip() + "…"


def _kv_numbers(numbers: dict[str, Any], limit: int = 4) -> str:
    items = []
    for key, val in numbers.items():
        if isinstance(val, (int, float)):
            items.append(f"{key}={val}")
        elif isinstance(val, str) and len(val) <= 24:
            items.append(f"{key}={val}")
        if len(items) >= limit:
            break
    return ", ".join(items)


def _evidence_line(ev: Any) -> str:
    nums = _kv_numbers(getattr(ev, "numbers", {}) or {})
    summary = _clip(getattr(ev, "summary", ""), 160)
    tail = f" | {nums}" if nums else ""
    return f"- [{ev.evidence_id}] {ev.query}: {summary}{tail}"


def _board_lines(board: Any) -> list[str]:
    lines: list[str] = []
    for label, bucket in (
        ("confirmed", getattr(board, "confirmed", []) or []),
        ("excluded", getattr(board, "excluded", []) or []),
        ("pending", getattr(board, "pending", []) or []),
    ):
        for item in bucket:
            eids = ",".join(getattr(item, "evidence_ids", []) or [])
            tag = f" <{eids}>" if eids else ""
            lines.append(f"- ({label}) {_clip(getattr(item, 'text', ''), 180)}{tag}")
    return lines


def build_context(
    suspicious: Any,
    manual: str,
    board: Any,
    evidence: Iterable[Any],
    tools: Iterable[str],
    *,
    budget: ContextBudget | None = None,
    extra_task: str = "",
) -> str:
    """Assemble the fixed-order, budget-trimmed agent context (appendix B)."""
    budget = budget or ContextBudget()
    evidence = list(evidence)

    task_lines = [
        f"device={suspicious.device} scene={suspicious.scene_segment} pair={suspicious.pair_id}",
        f"branch={getattr(suspicious.branch, 'value', suspicious.branch)}",
        f"triage_hint={_clip(suspicious.triage_hint, 300)}",
    ]
    if extra_task:
        task_lines.append(_clip(extra_task, 300))

    # Newest evidence first, capped, then trimmed to fit remaining budget.
    recent = evidence[-budget.max_evidence :]
    ev_lines = [_evidence_line(ev) for ev in recent]

    base = {
        "TASK": "\n".join(task_lines),
        "MANUAL": _clip(manual, budget.max_manual_chars),
        "FACT_BOARD": "\n".join(_board_lines(board)) or "(empty)",
        "EVIDENCE": "(none)",
        "TOOLS": ", ".join(tools),
        "CONTRACT": (
            "Output ONE JSON object only: "
            '{"kind":"tool|draw_conclusion|ask_human","tool":...,"args":{...},'
            '"facts":[{"op":"confirm|exclude|pending","text":"...","evidence_ids":["ev_<n>"]}],'
            '"hypothesis":...,"expected_evidence":...,"conclusion_text":...,'
            '"claims_present_wait":true|false,'
            '"hop_evidence":[["label","ev_<n>"]]}. '
            "claims_present_wait 必须显式表明你的结论是否主张『主线程在等呈现/等待 GPU』"
            "（marker 缺失只能说不可判，要输出 false）。"
            "facts updates the fact board from the evidence you just read (cite real ev_ ids). "
            'For tool "query" pass args={"sql":"SELECT ..."} to read the trace directly '
            "(single read-only SELECT). "
            "draw_conclusion must carry hop_evidence referencing real evidence ids."
        ),
    }

    def render(ev_block: str) -> str:
        base["EVIDENCE"] = ev_block
        return "\n\n".join(f"## {name}\n{base[name]}" for name in _SECTION_ORDER)

    # Trim evidence lines from the oldest until it fits.
    while ev_lines and len(render("\n".join(ev_lines))) > budget.max_chars:
        ev_lines.pop(0)
    text = render("\n".join(ev_lines) if ev_lines else "(none)")

    if len(text) > budget.max_chars:
        # Last resort: clip the manual harder.
        overflow = len(text) - budget.max_chars
        shorter = max(200, budget.max_manual_chars - overflow - 100)
        base["MANUAL"] = _clip(base["MANUAL"], shorter)
        text = render("\n".join(ev_lines) if ev_lines else "(none)")
    return text


def sub_agent_context(
    branch: Any,
    manual: str,
    evidence: Iterable[Any],
    *,
    focus_queries: Iterable[str],
    budget: ContextBudget | None = None,
) -> str:
    """A sub-agent only receives its own slice: a branch manual + the few
    evidence records relevant to its focus queries (appendix B: 子 Agent 只拿自己那份)."""
    budget = budget or ContextBudget(max_chars=3000, max_evidence=6)
    focus = set(focus_queries)
    picked = [ev for ev in evidence if getattr(ev, "query", "") in focus]
    lines = [_evidence_line(ev) for ev in picked[-budget.max_evidence :]]
    body = "\n".join(lines) if lines else "(none)"
    text = "\n\n".join(
        [
            f"## BRANCH\n{getattr(branch, 'value', branch)}",
            f"## MANUAL\n{_clip(manual, budget.max_manual_chars)}",
            f"## EVIDENCE\n{body}",
        ]
    )
    return _clip(text, budget.max_chars)
