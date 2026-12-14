from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from perf_agent.models import SessionMetrics


@dataclass
class SegmentAgg:
    device: str
    version: str
    scene_segment: str
    n: int
    mean_frame_ms: float
    p95_frame_ms: float
    over_budget_ratio: float
    wait_present_ratio: float
    long_frame_wait_ratio: float
    long_frame_wait_present_ratio: float
    gpu_read_bw_during: float
    gpu_busy_avg_during: float
    gpu_freq_min_during: float
    setpass: float
    particles: float
    perf_script_ms: float
    perf_gc_share: float
    session_ids: list[str]
    long_frame_wait_gpu_ratio: float = 0.0
    long_frames_avg: float = 0.0
    dc_avg: float = 0.0
    perf_measured_ratio: float = 0.0
    # False：组内有局缺 utilization，聚合表 Busy 列写「不可判」而非估算值。
    gpu_busy_assertable: bool = True
    # A8：段身份键（段名#出现次序）。多局不一致时写 mixed，提示这一段不可直接对。
    scene_key: str = ""


def _avg(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _busy_assertable(s: SessionMetrics) -> bool:
    missing = {
        m.strip().lower()
        for m in str(s.gpu_fill_missing or "").split(",")
        if m.strip()
    }
    return "utilization" not in missing


def aggregate_usable(sessions: list[SessionMetrics]) -> list[SegmentAgg]:
    """Stage 1: batch compare — 0 tokens. Aggregate by device/version/segment."""
    buckets: dict[tuple[str, str, str], list[SessionMetrics]] = defaultdict(list)
    for s in sessions:
        if not s.usable:
            continue
        buckets[(s.device, s.version, s.scene_segment)].append(s)

    out: list[SegmentAgg] = []
    for (device, version, seg), group in sorted(buckets.items()):
        out.append(
            SegmentAgg(
                device=device,
                version=version,
                scene_segment=seg,
                n=len(group),
                mean_frame_ms=_avg([g.mean_frame_ms for g in group]),
                p95_frame_ms=_avg([g.p95_frame_ms for g in group]),
                over_budget_ratio=_avg([g.over_budget_ratio for g in group]),
                wait_present_ratio=_avg([g.wait_present_ratio for g in group]),
                long_frame_wait_ratio=_avg([g.long_frame_wait_ratio for g in group]),
                long_frame_wait_present_ratio=_avg(
                    [g.long_frame_wait_present_ratio for g in group]
                ),
                long_frame_wait_gpu_ratio=_avg([g.long_frame_wait_gpu_ratio for g in group]),
                long_frames_avg=_avg([float(g.long_frame_count) for g in group]),
                dc_avg=_avg([g.fs_dc_avg for g in group]),
                gpu_read_bw_during=_avg([g.gpu_read_bw_during for g in group]),
                gpu_busy_avg_during=_avg([g.gpu_busy_avg_during for g in group]),
                gpu_freq_min_during=min(
                    (g.gpu_freq_min_during for g in group if g.gpu_freq_min_during > 0),
                    default=0.0,
                ),
                setpass=_avg([g.setpass for g in group]),
                particles=_avg([g.particles for g in group]),
                perf_script_ms=_avg([g.perf_script_ms for g in group]),
                perf_gc_share=_avg([g.perf_gc_share for g in group]),
                session_ids=[g.session_id for g in group],
                perf_measured_ratio=_avg(
                    [1.0 if g.perf_measured else 0.0 for g in group]
                ),
                gpu_busy_assertable=all(_busy_assertable(g) for g in group),
                scene_key=_common_scene_key(group),
            )
        )
    return out


def _common_scene_key(group: list[SessionMetrics]) -> str:
    """同一段的身份键是否一致：混了 boss_ult#1 与 boss_ult#2 就别直接对。"""
    keys = {s.scene_key or f"{s.scene_segment}#1" for s in group}
    if len(keys) == 1:
        return next(iter(keys))
    return "mixed"


@dataclass
class RegressionFlag:
    device: str
    scene_segment: str
    metric: str
    baseline: float
    current: float
    delta_pct: float
    sessions_deviating: list[str]
    consistent: bool


def find_regressions(
    sessions: list[SessionMetrics],
    *,
    budget_ms: float = 21.66,
    over_budget_lift: float = 0.08,
) -> list[RegressionFlag]:
    """Compare current sessions to baseline per device/segment; count how many deviate."""
    by_key: dict[tuple[str, str, str], list[SessionMetrics]] = defaultdict(list)
    for s in sessions:
        if s.usable:
            by_key[(s.device, s.version, s.scene_segment)].append(s)

    flags: list[RegressionFlag] = []
    devices_segs = {(d, seg) for (d, _v, seg) in by_key}
    for device, seg in sorted(devices_segs):
        base = by_key.get((device, "baseline", seg), [])
        cur = by_key.get((device, "current", seg), [])
        if not base or not cur:
            continue
        base_obr = _avg([b.over_budget_ratio for b in base])
        # Per-session deviation vs baseline max over_budget
        base_max = max(b.over_budget_ratio for b in base)
        deviant = [
            c.session_id
            for c in cur
            if c.over_budget_ratio > base_max + over_budget_lift
            or c.p95_frame_ms > budget_ms * 1.15
        ]
        cur_obr = _avg([c.over_budget_ratio for c in cur])
        if deviant or cur_obr > base_obr + over_budget_lift:
            flags.append(
                RegressionFlag(
                    device=device,
                    scene_segment=seg,
                    metric="over_budget_ratio",
                    baseline=base_obr,
                    current=cur_obr,
                    delta_pct=(cur_obr - base_obr) / max(base_obr, 1e-6) * 100,
                    sessions_deviating=deviant or [c.session_id for c in cur],
                    consistent=len(deviant) >= 2 or (not deviant and len(cur) >= 2),
                )
            )
            continue

        # FsProbe render counters catch intentional GPU content regressions
        # even when the capture has no WaitForPresent slices.
        for metric, getter, factor, min_lift in (
            ("particles", lambda s: s.particles, 1.5, 500.0),
            ("setpass", lambda s: s.setpass, 1.5, 50.0),
        ):
            base_vals = [getter(b) for b in base]
            cur_vals = [getter(c) for c in cur]
            base_avg = _avg(base_vals)
            cur_avg = _avg(cur_vals)
            base_peak = max(base_vals, default=0.0)
            stat_deviant = [
                c.session_id
                for c in cur
                if getter(c) >= max(base_peak * factor, base_peak + min_lift) and getter(c) > 0
            ]
            if not stat_deviant and cur_avg <= max(base_avg * factor, base_avg + min_lift):
                continue
            flags.append(
                RegressionFlag(
                    device=device,
                    scene_segment=seg,
                    metric=metric,
                    baseline=base_avg,
                    current=cur_avg,
                    delta_pct=(cur_avg - base_avg) / max(base_avg, 1e-6) * 100,
                    sessions_deviating=stat_deviant or [c.session_id for c in cur],
                    consistent=len(stat_deviant) >= 2 or (not stat_deviant and len(cur) >= 2),
                )
            )
            break
    return flags


# A8/A9：超预算帧里函数级 diff 的最少样本数（与「单帧 <20 只报出现过」同口径）。
FUNCTION_DIFF_MIN_SAMPLES = 20


@dataclass
class FunctionDiff:
    """跨采集函数级差分。

    键是 A8 的稳定身份（业务 `Assembly::C# 签名`，引擎 `模块!符号`），
    不是地址、不是 `+0x1c`、也不是展示名里的 `@文件:行号`。
    """

    device: str
    scene_segment: str
    key: str
    name: str
    baseline_share: float
    current_share: float
    delta: float
    baseline_samples: int
    current_samples: int
    reliable: bool
    baseline_sessions: list[str]
    current_sessions: list[str]


def _function_hits(
    group: list[SessionMetrics],
) -> tuple[dict[str, int], int, dict[str, str]]:
    """各局超预算帧的函数 hits / 统一分母 / 展示名（按身份键聚合）。"""
    hits: dict[str, int] = {}
    names: dict[str, str] = {}
    denominator = 0
    for session in group:
        denominator += int(session.perf_over_budget_samples or 0)
        for row in session.perf_top_over_budget or []:
            if not isinstance(row, dict):
                continue
            key = str(row.get("key") or row.get("name") or "")
            if not key:
                continue
            try:
                count = int(float(row.get("samples") or 0))
            except (TypeError, ValueError):
                count = 0
            hits[key] = hits.get(key, 0) + max(count, 0)
            names.setdefault(key, str(row.get("name") or key))
    return hits, denominator, names


def find_function_diff(
    sessions: list[SessionMetrics],
    *,
    min_samples: int = FUNCTION_DIFF_MIN_SAMPLES,
    min_delta: float = 0.03,
    top_n: int = 10,
) -> list[FunctionDiff]:
    """回答「这版是哪个函数变慢了」：同一段内，两版在超预算帧上的函数占比差。

    只比段内分布、不对帧；样本不足的条目仍然输出但 `reliable=False`，
    外壳只能报「出现过」，不能报倍数。
    """
    by_key: dict[tuple[str, str], list[SessionMetrics]] = defaultdict(list)
    for session in sessions:
        if session.usable:
            by_key[(session.device, session.scene_segment)].append(session)

    out: list[FunctionDiff] = []
    for (device, seg), group in sorted(by_key.items()):
        base = [s for s in group if s.version == "baseline"]
        cur = [s for s in group if s.version == "current"]
        if not base or not cur:
            continue
        base_hits, base_den, base_names = _function_hits(base)
        cur_hits, cur_den, cur_names = _function_hits(cur)
        if not base_den or not cur_den:
            continue
        rows: list[FunctionDiff] = []
        for key in set(base_hits) | set(cur_hits):
            base_samples = base_hits.get(key, 0)
            cur_samples = cur_hits.get(key, 0)
            base_share = base_samples / base_den
            cur_share = cur_samples / cur_den
            delta = cur_share - base_share
            if abs(delta) < min_delta:
                continue
            rows.append(
                FunctionDiff(
                    device=device,
                    scene_segment=seg,
                    key=key,
                    name=cur_names.get(key) or base_names.get(key) or key,
                    baseline_share=base_share,
                    current_share=cur_share,
                    delta=delta,
                    baseline_samples=base_samples,
                    current_samples=cur_samples,
                    reliable=base_samples >= min_samples and cur_samples >= min_samples,
                    baseline_sessions=[s.session_id for s in base],
                    current_sessions=[s.session_id for s in cur],
                )
            )
        rows.sort(key=lambda r: -r.delta)
        out.extend(rows[:top_n])
    return out