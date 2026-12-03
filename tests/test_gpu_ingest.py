from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pytest  # noqa: E402

from perf_agent.ingest.gpu_counters import query_perfetto_gpu_counters  # noqa: E402
from perf_agent.ingest.sources import attach_gpu_sources  # noqa: E402
from perf_agent.ingest.streamline import (  # noqa: E402
    find_streamline_csv,
    parse_streamline_csv,
)
from perf_agent.models import SessionMetrics  # noqa: E402


def _metrics() -> SessionMetrics:
    return SessionMetrics(device="vivo", version="current", session_id="c1", scene_segment="boss")


def test_parse_streamline_wide(tmp_path: Path):
    csv_path = tmp_path / "streamline_timeline.csv"
    csv_path.write_text(
        "Time (s),GPU utilization (%),Fragments,Tiler Active (%),Read bandwidth (MB/s),GPU frequency (MHz)\n"
        "0,80,120000,40,900,800\n"
        "1,90,140000,50,950,780\n",
        encoding="utf-8",
    )
    data = parse_streamline_csv(csv_path)
    assert data["ok"] is True
    assert data["utilization"] == pytest.approx(85.0)
    assert data["fragments"] == pytest.approx(130000.0)
    assert data["tiler"] == pytest.approx(45.0)
    assert data["read_bw"] == pytest.approx(925.0)
    assert data["freq_min"] == pytest.approx(780e6)


def test_parse_streamline_long(tmp_path: Path):
    csv_path = tmp_path / "mali_long.csv"
    csv_path.write_text(
        "name,value\nGPU utilization,75\nFragments,90000\nTiler Active,30\n",
        encoding="utf-8",
    )
    data = parse_streamline_csv(csv_path)
    assert data["ok"] is True
    assert data["utilization"] == pytest.approx(75.0)
    assert data["fragments"] == pytest.approx(90000.0)
    assert data["tiler"] == pytest.approx(30.0)


def test_attach_streamline_populates_metrics(tmp_path: Path):
    (tmp_path / "streamline_timeline.csv").write_text(
        "Time (s),GPU utilization (%),Fragments,Read bandwidth (MB/s)\n"
        "0,88,150000,870\n",
        encoding="utf-8",
    )
    assert find_streamline_csv(tmp_path) is not None
    metrics = _metrics()
    notes = attach_gpu_sources(tmp_path, metrics)
    assert metrics.gpu_source == "streamline"
    assert metrics.mali_utilization == pytest.approx(88.0)
    assert metrics.mali_fragments == pytest.approx(150000.0)
    assert metrics.gpu_busy_avg_during == pytest.approx(88.0)
    assert metrics.gpu_read_bw_during == pytest.approx(870.0)
    assert any("Mali/Streamline" in n for n in notes)


def test_attach_absent_source_is_honest(tmp_path: Path):
    metrics = _metrics()
    notes = attach_gpu_sources(tmp_path, metrics)
    assert metrics.gpu_source == ""
    assert any("未发现" in n for n in notes)


def test_gpu_counters_fail_gracefully(tmp_path: Path):
    trace = tmp_path / "x.perfetto-trace"
    trace.write_bytes(b"not a real trace")
    data = query_perfetto_gpu_counters(trace, tp=tmp_path / "nope.exe")
    assert data["ok"] is False
    assert data["source"] == "perfetto_gpu_counters"


def test_parse_streamline_busy_estimate_from_active_over_cycles(tmp_path: Path):
    """No Utilization column: Busy% should be estimated as GPU_ACTIVE / cycles."""
    csv_path = tmp_path / "mali_busy.csv"
    csv_path.write_text(
        "Time (s),GPU active cycles,GPU cycles,Fragments\n"
        "0,400,1000,120000\n"
        "1,600,1000,140000\n",
        encoding="utf-8",
    )
    data = parse_streamline_csv(csv_path)
    assert data["ok"] is True
    assert data["active_cycles"] == pytest.approx(500.0)
    assert data["cycles"] == pytest.approx(1000.0)
    assert data["busy_est_pct"] == pytest.approx(50.0)


def test_parse_mali_shader_core_and_missing(tmp_path: Path):
    csv_path = tmp_path / "mali_full.csv"
    csv_path.write_text(
        "Index (s),GPU Clock:Frequency (Device #0),Mali GPU Cycles:GPU active,"
        "Mali Shader Core Cycles:Any workload active,Mali Shader Core Cycles:Main phase active\n"
        "0.0,1468922166,567,6898,6838\n"
        "1.0,1468922166,600,7000,6900\n",
        encoding="utf-8",
    )
    data = parse_streamline_csv(csv_path)
    assert data["ok"] is True
    assert data["shader_core_active"] > 0
    assert data["shader_core_main"] > 0
    assert data["shader_ratio"] > 0
    # 没有 utilization / fragment 计数器 → 明确列为缺失
    assert "fragments" in data["missing_metrics"]
    assert data["fragments_source"] == "missing"


def test_parse_fragment_shader_cycles_alias(tmp_path: Path):
    csv_path = tmp_path / "mali_frag.csv"
    csv_path.write_text(
        "Time (s),Fragment Shader Cycles,GPU active cycles\n"
        "0,1200,900\n"
        "1,1800,1000\n",
        encoding="utf-8",
    )
    data = parse_streamline_csv(csv_path)
    assert data["fragments"] == pytest.approx(1500.0)
    assert "fragments" not in data["missing_metrics"]


def test_busy_real_from_active_duration_freq(tmp_path: Path):
    csv_path = tmp_path / "mali_busyreal.csv"
    csv_path.write_text(
        "Time (s),GPU active cycles,GPU frequency (MHz)\n"
        "0,1000000000,1000\n"
        "1,1000000000,1000\n",
        encoding="utf-8",
    )
    data = parse_streamline_csv(csv_path)
    # 2e9 active cycles / (1s × 1000MHz=1e9) = 200% → cap 100
    assert data["busy_real_pct"] == pytest.approx(100.0)
