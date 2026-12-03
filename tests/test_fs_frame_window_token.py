"""A9/A10：fs_frame_window 必须暴露 frame_token，与 *_during 语义分开。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.ingest.fs_tables import FS_VIEW_DDL  # noqa: E402
import perf_agent.ingest.reduce as R  # noqa: E402


def test_fs_frame_window_ddl_exposes_frame_token():
    ddl = FS_VIEW_DDL["fs_frame_window"]
    assert "frame_token" in ddl
    assert "fs.frame_token" in ddl
    assert "fs.frame_token_for" in ddl
    assert "LAG(" in ddl


def test_fs_token_by_frame_prefers_view_when_session_active(monkeypatch):
    """warm session 下优先读 fs_frame_window.frame_token，与表层口径一致。"""
    monkeypatch.setattr(R, "_has_session", lambda _trace: True)
    monkeypatch.setattr(
        R,
        "query_csv",
        lambda *a, **k: [
            {"reported_frame": "10", "frame_token": "1001"},
            {"reported_frame": "11", "frame_token": "1002"},
        ],
    )
    assert R._fs_token_by_frame(Path("x.trace"), tp=Path("tp")) == {10: 1001, 11: 1002}
