from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.kernel.causes_taxonomy import CAUSES, all_cause_ids, causes_for
from perf_agent.kernel.manuals import MANUALS, manual_for
from perf_agent.models import Branch, SessionMetrics
from perf_agent.ingest.reduce import ClockContext
from perf_agent.ingest.snapdragon import aggregate_window, parse_csv
from perf_agent.shell.compare import find_regressions
from perf_agent.shell.triage import route_branch


def _base(**kw) -> SessionMetrics:
    defaults = dict(
        device="mid",
        version="baseline",
        session_id="baseline1",
        scene_segment="boss_ult",
        wait_present_ratio=0.20,
        wait_commands_ratio=0.05,
        loading_overlap_ratio=0.05,
        runnable_ratio=0.10,
        perf_script_ms=3.0,
        perf_gc_share=0.04,
        perf_measured=True,
        cpu_freq_ratio=1.0,
        memory_pressure=0.2,
    )
    defaults.update(kw)
    return SessionMetrics(**defaults)


def _cur(**kw) -> SessionMetrics:
    return _base(version="current", session_id="session1", **kw)


def test_taxonomy_covers_four_branches():
    ids = all_cause_ids()
    assert len(ids) >= 20
    for b in Branch:
        assert len(causes_for(b)) >= 4
    assert len(CAUSES) == len(set(ids))


def test_manuals_embed_taxonomy():
    for b in Branch:
        text = manual_for(b)
        assert "子原因全表" in text
        assert len(text) > 800
        # at least one cause id from that branch appears
        assert any(c.id in text for c in causes_for(b))
    assert set(MANUALS) == set(Branch)


def test_route_fs_render_counters_gpu():
    branch, hint = route_branch(
        _cur(wait_present_ratio=0.10, particles=4200, setpass=140),
        _base(wait_present_ratio=0.10, particles=800, setpass=85),
    )
    assert branch == Branch.GPU
    assert "FsProbe" in hint


def test_route_wait_present_gpu():
    branch, hint = route_branch(
        _cur(wait_present_ratio=0.55),
        _base(wait_present_ratio=0.22),
    )
    assert branch == Branch.GPU
    assert "WaitForPresent" in hint


def test_route_wait_commands_cpu():
    branch, hint = route_branch(
        _cur(wait_present_ratio=0.10, wait_commands_ratio=0.40),
        _base(wait_present_ratio=0.10, wait_commands_ratio=0.08),
    )
    assert branch == Branch.CPU
    assert "WaitForCommands" in hint


def test_route_shader_compile_loading():
    branch, hint = route_branch(
        _cur(wait_present_ratio=0.10, shader_compile_ratio=0.20),
        _base(wait_present_ratio=0.10, shader_compile_ratio=0.01),
    )
    assert branch == Branch.LOADING
    assert "shader_compile" in hint


def test_route_loading_overlap():
    branch, hint = route_branch(
        _cur(wait_present_ratio=0.10, loading_overlap_ratio=0.45),
        _base(wait_present_ratio=0.10, loading_overlap_ratio=0.05),
    )
    assert branch == Branch.LOADING


def test_route_thermal_throttled_goes_scheduler():
    """热/降频优先拦截：即便 WaitForPresent 高，判为降频也先走 Scheduler 建议重测。"""
    branch, hint = route_branch(
        _cur(wait_present_ratio=0.60, thermal_throttled=True, cpu_freq_ratio=0.6),
        _base(wait_present_ratio=0.22, cpu_freq_ratio=1.0),
    )
    assert branch == Branch.SCHEDULER
    assert "热/降频" in hint


def test_route_cpu_freq_drop_goes_scheduler():
    """未到 thermal 门槛，但 CPU 频率相对基线明显下降 → 先排除频率受限。"""
    branch, hint = route_branch(
        _cur(wait_present_ratio=0.10, cpu_freq_ratio=0.70),
        _base(wait_present_ratio=0.10, cpu_freq_ratio=1.0),
    )
    assert branch == Branch.SCHEDULER
    assert "cpu_freq_ratio" in hint


def test_route_physics_cpu():
    branch, hint = route_branch(
        _cur(wait_present_ratio=0.10, physics_ms=4.0),
        _base(wait_present_ratio=0.10, physics_ms=1.0),
    )
    assert branch == Branch.CPU
    assert "物理" in hint


def test_route_runnable_scheduler():
    branch, hint = route_branch(
        _cur(wait_present_ratio=0.10, runnable_ratio=0.50),
        _base(wait_present_ratio=0.10, runnable_ratio=0.12),
    )
    assert branch == Branch.SCHEDULER
    assert "Runnable" in hint


def test_clock_context_converts_three_tool_domains() -> None:
    clock = ClockContext(
        realtime_offset_ns=-1_699_999_000_000_000_000,
        monotonic_offset_ns=100_000_000_000,
        capture_start_boottime_ns=1_000_000_000_000,
        pc_to_phone_offset_ns=20_000_000,
        simpleperf_offset_ns=0,
    )
    assert clock.realtime_to_boottime(1_700_000_000_000_000_000) == 1_000_000_000_000
    assert clock.monotonic_to_boottime(900_000_000_000) == 1_000_000_000_000
    assert clock.pc_wall_to_boottime(1_699_999_999_980_000_000) == 1_000_000_000_000
    assert clock.relative_to_boottime(500_000_000) == 1_000_500_000_000


def test_snapdragon_relative_time_and_window_aggregation(tmp_path: Path) -> None:
    csv_path = tmp_path / "gpu.csv"
    csv_path.write_text(
        "Time (ms),GPU Busy (%),Read BW (MB/s),GPU Freq (MHz)\n"
        "0,10,100,600\n"
        "10,20,200,600\n"
        "20,30,300,580\n"
        "30,40,400,580\n",
        encoding="utf-8",
    )
    clock = ClockContext(
        realtime_offset_ns=0,
        monotonic_offset_ns=0,
        capture_start_boottime_ns=1_000_000_000,
    )
    parsed = parse_csv(csv_path, clock=clock)
    assert parsed["ok"] is True
    assert parsed["time_base"] == "relative"
    assert parsed["time_unit"] == "ms"
    assert parsed["samples"][0].ts_ns == 1_000_000_000
    assert parsed["samples"][1].ts_ns == 1_010_000_000

    stats = aggregate_window(parsed["samples"], 1_005_000_000, 1_025_000_000)
    assert stats["gpu_busy_avg"] > 10
    assert stats["gpu_read_bw_avg"] > 100
    assert stats["gpu_read_bw_max"] == 300
    assert stats["gpu_freq_min"] == 580


def test_snapdragon_absolute_pc_time_converts_to_boottime(tmp_path: Path) -> None:
    csv_path = tmp_path / "gpu.csv"
    csv_path.write_text(
        "Time (ms),GPU Busy (%),Read BW (MB/s)\n"
        "1700000000000,50,200\n"
        "1700000000010,60,220\n",
        encoding="utf-8",
    )
    clock = ClockContext(
        realtime_offset_ns=-1_699_999_000_000_000_000,
        capture_start_boottime_ns=0,
    )
    parsed = parse_csv(csv_path, clock=clock)
    assert parsed["time_base"] == "absolute"
    assert parsed["samples"][0].ts_ns == 1_000_000_000_000


if __name__ == "__main__":
    test_taxonomy_covers_four_branches()
    test_manuals_embed_taxonomy()
    test_route_wait_present_gpu()
    test_route_wait_commands_cpu()
    test_route_shader_compile_loading()
    test_route_loading_overlap()
    test_route_thermal_throttled_goes_scheduler()
    test_route_cpu_freq_drop_goes_scheduler()
    test_route_physics_cpu()
    test_route_runnable_scheduler()
    print("ok", "causes=", len(CAUSES))


def test_find_regressions_catches_particles_only():
    base = _base(particles=800, setpass=85, over_budget_ratio=0.10, p95_frame_ms=18)
    cur = _cur(particles=4200, setpass=140, over_budget_ratio=0.10, p95_frame_ms=18)
    flags = find_regressions([base, cur], budget_ms=21.66)
    assert any(f.metric == "particles" for f in flags)
    p = [f for f in flags if f.metric == "particles"][0]
    assert p.current == 4200 and p.baseline == 800
