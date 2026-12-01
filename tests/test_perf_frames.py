from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.ingest.perf_frames import (  # noqa: E402
    Frame,
    MethodMap,
    PerfSample,
    attribute_samples,
    is_business_assembly,
    load_line_map,
    load_method_map,
    normalize_symbol,
)


def _method_map(tmp_path: Path) -> MethodMap:
    path = tmp_path / "MethodMap.tsv"
    path.write_text(
        "C++ Symbol\tC# Signature\tAssembly\n"
        "BossRoom::BossAI::Update_m42\tBossAI.Update()\tAssembly-CSharp\n"
        "UnityEngine::Renderer::SetPass_m1\tRenderer.SetPass()\tUnityEngine.CoreModule\n",
        encoding="utf-8",
    )
    return load_method_map(path)


def test_method_map_parses_symbols_and_assembly(tmp_path: Path) -> None:
    mapping = _method_map(tmp_path)
    hit = mapping.lookup("libil2cpp.so!BossRoom::BossAI::Update_m42+0x1c")
    assert hit == ("BossAI.Update()", "Assembly-CSharp")
    assert is_business_assembly("Assembly-CSharp")
    assert not is_business_assembly("UnityEngine.CoreModule")


def test_line_map_nearest_line_and_gap_limit(tmp_path: Path) -> None:
    path = tmp_path / "LineNumberMappings.json"
    path.write_text(
        '{"methods": [{"cpp_file": "BossAI.cpp", "cpp_line": 120, '
        '"csharp_file": "BossAI.cs", "csharp_line": 45}]}',
        encoding="utf-8",
    )
    line_map = load_line_map(path)
    assert line_map.lookup("cpp/BossAI.cpp", 130) == ("BossAI.cs", 45)
    # 超过 50 行放弃映射（A6 口径）
    assert line_map.lookup("cpp/BossAI.cpp", 300) is None


def test_normalize_symbol_strips_offsets_and_suffixes() -> None:
    assert normalize_symbol("libil2cpp.so!Foo::Bar_m12+0x1c") == "foo::bar"


def _business_sample(ts_ms: float) -> PerfSample:
    return PerfSample(
        ts_ns=int(ts_ms * 1_000_000),
        thread="UnityMain",
        stack=[
            ("BossRoom::BossAI::Update_m42", "libil2cpp.so"),
            ("PlayerLoop", "libunity.so"),
        ],
    )


def _gc_sample(ts_ms: float) -> PerfSample:
    return PerfSample(
        ts_ns=int(ts_ms * 1_000_000),
        thread="UnityMain",
        stack=[
            ("il2cpp::gc::GarbageCollector::Collect", "libil2cpp.so"),
        ],
    )


def test_attribute_samples_assigns_by_frame_and_reports_rule(tmp_path: Path) -> None:
    frames = [
        Frame(seq=1, ts_ns=0, dur_ns=16_000_000),  # 16ms，正常帧
        Frame(seq=2, ts_ns=100_000_000, dur_ns=50_000_000),  # 50ms，超预算
    ]
    samples = [_business_sample(10)] * 25 + [_gc_sample(5)] * 5
    # 帧 1 内 5 个样本（<20 → 不报毫秒）；帧 2 内 25 个业务样本
    samples += [_business_sample(110)] * 25
    result = attribute_samples(
        frames,
        samples,
        budget_ms=21.66,
        method_map=_method_map(tmp_path),
    )
    assert result["measured"] is True
    assert result["sample_assigned"] == 55
    first, second = result["frames"]
    assert first["frame_seq"] == 1 and first["samples"] == 30
    assert first["ms_reported"] is True
    assert second["frame_seq"] == 2 and second["samples"] == 25
    assert second["over_budget"] is True
    assert result["over_budget_samples"] == 25
    assert result["script_share"] == 1.0
    assert result["gc_share"] == 0.0
    assert result["top_over_budget"][0]["name"].startswith("BossAI.Update()")


def test_attribute_samples_left_closed_right_open(tmp_path: Path) -> None:
    frames = [
        Frame(seq=1, ts_ns=0, dur_ns=100_000_000),
        Frame(seq=2, ts_ns=100_000_000, dur_ns=50_000_000),
    ]
    # 正好落在 [100ms) 上 → 属于第 2 帧（左闭右开）
    samples = [_business_sample(100)] * 20
    result = attribute_samples(frames, samples, budget_ms=21.66)
    first, second = result["frames"]
    assert first["samples"] == 0
    assert second["samples"] == 20


def test_gap_between_frames_is_dropped(tmp_path: Path) -> None:
    frames = [
        Frame(seq=1, ts_ns=0, dur_ns=10_000_000),
        Frame(seq=2, ts_ns=50_000_000, dur_ns=10_000_000),
    ]
    samples = [_business_sample(30)] * 5  # 落在帧间空隙
    result = attribute_samples(frames, samples, budget_ms=21.66)
    assert result["sample_assigned"] == 0
    assert result["measured"] is False


def test_sparse_frame_only_reports_presence() -> None:
    frames = [Frame(seq=1, ts_ns=0, dur_ns=80_000_000)]
    samples = [_business_sample(10)] * 5
    result = attribute_samples(frames, samples, budget_ms=21.66)
    frame = result["frames"][0]
    assert frame["samples"] == 5
    assert frame["ms_reported"] is False
    assert all(item["ms"] is None for item in frame["top"])


def test_attribute_samples_carries_identity_key(tmp_path: Path) -> None:
    """A8：输出里必须有按身份键（Assembly::签名 / 模块!符号）聚合的条目。"""
    frames = [Frame(seq=1, ts_ns=0, dur_ns=50_000_000)]
    samples = [_business_sample(10)] * 25 + [_gc_sample(5)] * 5
    result = attribute_samples(
        frames, samples, budget_ms=21.66, method_map=_method_map(tmp_path)
    )
    top = result["top_over_budget"]
    assert top
    assert all("key" in item for item in top)
    assert all("key" in row for row in result["diff"])
    assert any(item["key"].startswith("Assembly-CSharp::") for item in top)
    # 展示名只负责给人读，key 才负责跨采集认同
    assert top[0]["key"] == "Assembly-CSharp::BossAI.Update()"
