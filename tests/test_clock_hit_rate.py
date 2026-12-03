from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.ingest.reduce import _hit_rate_against_intervals  # noqa: E402


def test_hit_rate_ignores_samples_before_sched_coverage() -> None:
    # Running: [1000, 2000), coverage same. Early sample at 100 must not tank the rate.
    intervals = [(1000, 2000), (2100, 3000)]
    samples = [100, 150, 1100, 2200, 2500]  # 2 early + 3 in window (all hit)
    rate = _hit_rate_against_intervals(
        samples, intervals, coverage_start=1000, coverage_end=3000
    )
    assert rate == 1.0


def test_hit_rate_counts_miss_inside_coverage_window() -> None:
    intervals = [(1000, 2000)]
    samples = [1500, 2050, 2500]  # 1 hit, 1 miss in window, 1 outside after end
    rate = _hit_rate_against_intervals(
        samples, intervals, coverage_start=1000, coverage_end=2400
    )
    assert rate == 0.5


def test_hit_rate_none_when_no_overlap() -> None:
    intervals = [(1000, 2000)]
    samples = [100, 200]
    assert (
        _hit_rate_against_intervals(
            samples, intervals, coverage_start=1000, coverage_end=2000
        )
        is None
    )
