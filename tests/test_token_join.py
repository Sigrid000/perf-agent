from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import perf_agent.ingest.reduce as R  # noqa: E402


def _patch_rows(monkeypatch, rows):
    monkeypatch.setattr(R, "query_csv", lambda *a, **k: rows)


def test_token_pairing_basic(monkeypatch):
    """正常的 (token, for) 交替写入：每帧拿到自己的 token。"""
    rows = [
        {"ts": "1", "name": "fs.frame_token", "value": "100"},
        {"ts": "2", "name": "fs.frame_token_for", "value": "1"},
        {"ts": "3", "name": "fs.frame_token", "value": "101"},
        {"ts": "4", "name": "fs.frame_token_for", "value": "2"},
    ]
    _patch_rows(monkeypatch, rows)
    assert R._fs_token_by_frame(Path("x.trace"), tp=Path("tp")) == {1: 100, 2: 101}


def test_token_pairing_does_not_rebind_stale_token(monkeypatch):
    """连续两个 frame_token_for 没有新 token 时，不能把旧 token 复绑到第二帧。"""
    rows = [
        {"ts": "1", "name": "fs.frame_token", "value": "100"},
        {"ts": "2", "name": "fs.frame_token_for", "value": "1"},
        {"ts": "3", "name": "fs.frame_token_for", "value": "2"},  # 无新 token → 跳过
    ]
    _patch_rows(monkeypatch, rows)
    assert R._fs_token_by_frame(Path("x.trace"), tp=Path("tp")) == {1: 100}


def test_token_pairing_skips_non_positive_frame(monkeypatch):
    """frame_token_for <= 0 或缺失前置 token 时，不应产生条目。"""
    rows = [
        {"ts": "1", "name": "fs.frame_token_for", "value": "5"},  # 前面无 token
        {"ts": "2", "name": "fs.frame_token", "value": "200"},
        {"ts": "3", "name": "fs.frame_token_for", "value": "0"},   # 非正帧号
    ]
    _patch_rows(monkeypatch, rows)
    assert R._fs_token_by_frame(Path("x.trace"), tp=Path("tp")) == {}
