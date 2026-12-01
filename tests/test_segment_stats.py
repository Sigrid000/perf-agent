from __future__ import annotations

from perf_agent.ingest.perf_frames import Frame
from perf_agent.ingest.reduce import _fill_segment_stats
from perf_agent.ingest.identity import segment_key


def _seg(name: str, occurrence: int, start_ns: int, end_ns: int) -> dict:
    return {
        "name": name,
        "seg_id": 0,
        "occurrence": occurrence,
        "key": segment_key(name, occurrence),
        "start_ns": start_ns,
        "end_ns": end_ns,
    }


def test_fill_segment_stats_按段统计不合并同名不同次():
    frames = [
        Frame(seq=1, ts_ns=0, dur_ns=16_000_000),     # 16 ms，正常帧，属 segment #1
        Frame(seq=2, ts_ns=16_000_000, dur_ns=40_000_000),  # 40 ms，超预算，属 segment #1
        Frame(seq=3, ts_ns=56_000_000, dur_ns=16_000_000),  # 正常帧，属 segment #2
    ]
    segs = [
        _seg("boss_ult", 1, 0, 32_000_000),   # 帧 1、2
        _seg("boss_ult", 2, 32_000_000, 72_000_000),  # 帧 3
    ]
    out = _fill_segment_stats(segs, frames, budget_ms=21.66)

    assert out[0]["key"] == "boss_ult#1"
    assert out[0]["frames"] == 2
    assert out[0]["over_budget_frames"] == 1
    assert abs(out[0]["over_budget_ratio"] - 0.5) < 1e-9
    assert abs(out[0]["mean_frame_ms"] - 28.0) < 1e-9

    assert out[1]["key"] == "boss_ult#2"
    assert out[1]["frames"] == 1
    assert out[1]["over_budget_frames"] == 0
    assert abs(out[1]["over_budget_ratio"] - 0.0) < 1e-9

    # 跨采集不能认 name，只能认 name#occurrence
    assert out[0]["key"] != out[1]["key"]
    assert out[0]["key"] == "boss_ult#1"
    assert out[1]["key"] == "boss_ult#2"


def test_fill_segment_stats_空输入不崩():
    assert _fill_segment_stats([], [], budget_ms=21.66) == []
