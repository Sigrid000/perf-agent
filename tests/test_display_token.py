from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.ingest import reduce  # noqa: E402


def _fake_query(rows_by_kind: dict[str, list[dict[str, str]]]):
    """按 SQL 里出现的表名分发伪行，替代真实 trace_processor。"""

    def q(trace, sql, *, tp=None):
        if "fs.frame_token" in sql:
            return rows_by_kind["fs"]
        if "actual_frame_timeline_slice" in sql:
            return rows_by_kind["display"]
        return []

    return q


def test_fs_token_by_frame_pairs_token_with_present_latency(monkeypatch):
    """token 与 fs.frame 的配对要按写入顺序，允许 present 延迟（token 先写、归属后写）。"""
    rows = [
        {"ts": "1", "name": "fs.frame_token", "value": "1001"},
        {"ts": "2", "name": "fs.frame_token_for", "value": "10"},
        {"ts": "3", "name": "fs.frame_token", "value": "1002"},
        {"ts": "4", "name": "fs.frame_token_for", "value": "11"},
    ]
    monkeypatch.setattr(reduce, "query_csv", _fake_query({"fs": rows, "display": []}))
    out = reduce._fs_token_by_frame(Path("x.trace"), tp=Path("tp"))
    assert out == {10: 1001, 11: 1002}


def test_display_info_by_token_keys_both_tokens(monkeypatch):
    """系统表按 display_frame_token 与 surface_frame_token 两列都建键。"""
    rows = [
        {"dft": "1001", "sft": "5001", "present_type": "1", "on_time": "true", "jank_type": "none"},
        {"dft": "1002", "sft": "", "present_type": "2", "on_time": "false", "jank_type": "Buffer Stuffing"},
    ]
    monkeypatch.setattr(reduce, "query_csv", _fake_query({"fs": [], "display": rows}))
    info, source = reduce._display_info_by_token(Path("x.trace"), tp=Path("tp"))
    assert source == "actual_frame_timeline_slice"
    assert 1001 in info and 5001 in info  # dft 与 sft 都做键
    assert info[1001]["jank"] is False
    assert info[1002]["jank"] is True
    assert info[1001]["present_type"] == 1


def test_token_join_counts_end_to_end(monkeypatch):
    """端到端：应用帧→token→显示侧信息，统计命中/jank 与 ingest 内联逻辑一致。"""
    fs_rows = [
        {"ts": "1", "name": "fs.frame_token", "value": "1001"},
        {"ts": "2", "name": "fs.frame_token_for", "value": "10"},
        {"ts": "3", "name": "fs.frame_token", "value": "1002"},
        {"ts": "4", "name": "fs.frame_token_for", "value": "11"},
    ]
    display_rows = [
        {"dft": "1001", "sft": "", "present_type": "1", "on_time": "true", "jank_type": "none"},
        {"dft": "1002", "sft": "", "present_type": "2", "on_time": "false", "jank_type": "Buffer Stuffing"},
    ]
    monkeypatch.setattr(reduce, "query_csv", _fake_query({"fs": fs_rows, "display": display_rows}))
    token_by_frame = reduce._fs_token_by_frame(Path("x.trace"), tp=Path("tp"))
    info_by_token, _ = reduce._display_info_by_token(Path("x.trace"), tp=Path("tp"))
    joined = [f for f, t in token_by_frame.items() if t in info_by_token]
    jank = [f for f in joined if info_by_token[token_by_frame[f]]["jank"]]
    assert sorted(joined) == [10, 11]
    assert jank == [11]


def test_no_fs_token_means_unavailable(monkeypatch):
    """游戏没上报 fs.frame_token 时，配对表为空（对应『不可用』分支）。"""
    monkeypatch.setattr(reduce, "query_csv", _fake_query({"fs": [], "display": []}))
    assert reduce._fs_token_by_frame(Path("x.trace"), tp=Path("tp")) == {}
