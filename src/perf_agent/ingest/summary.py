from __future__ import annotations

import json
from pathlib import Path

from perf_agent.models import SessionMetrics, to_session_summary

# 每局摘要 JSON 的固定 schema 版本号。字段结构一旦变化就升版本，
# 让下游 json2parquet.py / DuckDB 能识别并做迁移。
SUMMARY_SCHEMA_VERSION = 1


def write_session_summary(session: SessionMetrics, out_dir: Path | str) -> Path:
    """把单局摘要写成固定口径 JSON（文件名稳定，便于批量转 Parquet）。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": SUMMARY_SCHEMA_VERSION,
        **to_session_summary(session),
    }
    path = out / f"session_{session.session_id}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_session_summaries(
    sessions: list[SessionMetrics], out_dir: Path | str
) -> list[Path]:
    return [write_session_summary(s, out_dir) for s in sessions]
