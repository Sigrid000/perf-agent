from __future__ import annotations

import json
import re
from typing import Any

PLAN_KINDS = frozenset({"tool", "draw_conclusion", "ask_human"})

_ALLOWED_KEYS = frozenset(
    {
        "kind",
        "tool",
        "args",
        "facts",
        "hypothesis",
        "expected_evidence",
        "conclusion_text",
        "hop_evidence",
        "claims_present_wait",
    }
)

_EVID_RE = re.compile(r"^ev_\d+$")


class SchemaError(ValueError):
    """Raised when a model-produced plan step violates the strict schema."""


def extract_json(text: str) -> dict[str, Any]:
    """Pull the first JSON object out of a model response."""
    if not isinstance(text, str) or not text.strip():
        raise SchemaError("empty model response")
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise SchemaError("no JSON object found in response")
    blob = text[start : end + 1]
    try:
        data = json.loads(blob)
    except json.JSONDecodeError as exc:
        raise SchemaError(f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SchemaError("plan payload must be a JSON object")
    return data


def _require_str(payload: dict[str, Any], key: str, *, non_empty: bool = False) -> str:
    val = payload.get(key)
    if not isinstance(val, str):
        raise SchemaError(f"field {key!r} must be a string")
    if non_empty and not val.strip():
        raise SchemaError(f"field {key!r} must be non-empty")
    return val


def _validate_hops(payload: dict[str, Any]) -> list[list[str]]:
    hops = payload.get("hop_evidence")
    if hops is None:
        return []
    if not isinstance(hops, list):
        raise SchemaError("hop_evidence must be a list")
    out: list[list[str]] = []
    for i, hop in enumerate(hops):
        if not isinstance(hop, (list, tuple)) or len(hop) != 2:
            raise SchemaError(f"hop_evidence[{i}] must be [label, evidence_id]")
        label, eid = hop
        if not isinstance(label, str) or not label.strip():
            raise SchemaError(f"hop_evidence[{i}] label must be non-empty string")
        if not isinstance(eid, str) or not _EVID_RE.match(eid):
            raise SchemaError(f"hop_evidence[{i}] evidence_id must look like ev_<n>")
        out.append([label, eid])
    return out


def _validate_args(payload: dict[str, Any]) -> dict[str, Any]:
    """tool 步骤的可选参数（如 query 的 sql）。只允许标量，防注入大对象。"""
    args = payload.get("args")
    if args is None:
        return {}
    if not isinstance(args, dict):
        raise SchemaError("args must be a JSON object")
    if len(args) > 8:
        raise SchemaError("args has too many keys")
    out: dict[str, Any] = {}
    for k, v in args.items():
        if not isinstance(k, str) or not k:
            raise SchemaError("args keys must be non-empty strings")
        if not isinstance(v, (str, int, float, bool)):
            raise SchemaError(f"args[{k!r}] must be a scalar")
        out[k] = v
    return out


def _validate_facts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """LLM 驱动的事实板增量：[{op: confirm|exclude|pending, text, evidence_ids}]。"""
    facts = payload.get("facts")
    if facts is None:
        return []
    if not isinstance(facts, list):
        raise SchemaError("facts must be a list")
    if len(facts) > 12:
        raise SchemaError("facts has too many items")
    out: list[dict[str, Any]] = []
    for i, f in enumerate(facts):
        if not isinstance(f, dict):
            raise SchemaError(f"facts[{i}] must be an object")
        op = f.get("op")
        if op not in {"confirm", "exclude", "pending"}:
            raise SchemaError(f"facts[{i}].op must be confirm|exclude|pending")
        text = f.get("text")
        if not isinstance(text, str) or not text.strip():
            raise SchemaError(f"facts[{i}].text must be non-empty")
        ids = f.get("evidence_ids") or []
        if not isinstance(ids, list) or any(
            not isinstance(e, str) or not _EVID_RE.match(e) for e in ids
        ):
            raise SchemaError(f"facts[{i}].evidence_ids must be a list of ev_<n>")
        out.append({"op": op, "text": text, "evidence_ids": ids})
    return out


def validate_plan(payload: dict[str, Any], allowed_tools: set[str] | frozenset[str]) -> dict[str, Any]:
    """Strictly validate a model plan step; return a normalized dict.

    Rejects unknown keys, wrong types, unknown tools and malformed evidence ids.
    """
    if not isinstance(payload, dict):
        raise SchemaError("plan payload must be an object")

    unknown = set(payload) - _ALLOWED_KEYS
    if unknown:
        raise SchemaError(f"unknown fields: {sorted(unknown)}")

    kind = payload.get("kind")
    if kind not in PLAN_KINDS:
        raise SchemaError(f"kind must be one of {sorted(PLAN_KINDS)}, got {kind!r}")

    normalized: dict[str, Any] = {"kind": kind}

    if kind == "tool":
        tool = payload.get("tool")
        if not isinstance(tool, str) or not tool:
            raise SchemaError("tool step requires non-empty 'tool'")
        if tool not in allowed_tools:
            raise SchemaError(f"tool not allowed: {tool!r}")
        normalized["tool"] = tool
        if "args" in payload:
            normalized["args"] = _validate_args(payload)
        if "facts" in payload:
            normalized["facts"] = _validate_facts(payload)
        if "hypothesis" in payload:
            normalized["hypothesis"] = _require_str(payload, "hypothesis")
        if "expected_evidence" in payload:
            normalized["expected_evidence"] = _require_str(payload, "expected_evidence")
    elif kind == "draw_conclusion":
        normalized["conclusion_text"] = _require_str(payload, "conclusion_text", non_empty=True)
        hops = _validate_hops(payload)
        if not hops:
            raise SchemaError("draw_conclusion requires non-empty hop_evidence")
        normalized["hop_evidence"] = hops
    else:  # ask_human
        normalized["conclusion_text"] = _require_str(payload, "conclusion_text", non_empty=True)

    claims = payload.get("claims_present_wait")
    if claims is not None:
        if not isinstance(claims, bool):
            raise SchemaError("claims_present_wait must be a boolean")
        normalized["claims_present_wait"] = claims

    return normalized


def parse_and_validate(text: str, allowed_tools: set[str] | frozenset[str]) -> dict[str, Any]:
    return validate_plan(extract_json(text), allowed_tools)
