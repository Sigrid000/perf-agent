"""长帧归因：用现有 trace 回答「长帧里主线程到底在等谁」。

不依赖 Unity 引擎 marker（release 包里已被 strip），改用这轮体检发现的真实仪器：
  app 侧   SwappyVk_queuePresent / QueuePresentKHR / swappy waitUntil / getSwapIntervalNS
  系统侧   Waiting on GPU / Waiting on HWC / expectedSignaledPresentFence
  内核侧   wait_dma_fence_src
  计数器   gpufreq / RenderRate（时间加权，长帧 vs 正常帧）

用法：
  python scripts\\long_frame_attrib.py data\\sessions\\vivo_current_r1_20261129_012345\\system.perfetto-trace
"""

from __future__ import annotations

import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.ingest.paths import TRACE_PROCESSOR  # noqa: E402
from perf_agent.ingest.trace_processor import query_csv  # noqa: E402

BUDGET_NS = 8.33e6
LONG_FACTOR = 1.5

SLICE_WHERE = (
    "s.name LIKE '%SwappyVk_queuePresent%' OR s.name = 'QueuePresentKHR' "
    "OR s.name LIKE '%waitUntil%' OR s.name LIKE '%SwappyVk_getSwapIntervalNS%' "
    "OR s.name LIKE '%Waiting on GPU%' OR s.name LIKE '%Waiting on HWC%' "
    "OR s.name LIKE '%expectedSignaledPresentFence%' OR s.name LIKE '%wait_dma_fence_src%'"
)

BLOCKED_STATES = {"S", "D", "I"}
RUNNABLE_STATES = {"R", "R+"}
RUNNING_STATES = {"Running", "R"}


def q(trace: Path, sql: str, label: str) -> list[dict[str, str]]:
    try:
        return query_csv(trace, sql)
    except Exception as exc:  # noqa: BLE001
        print(f"  [skip] {label}: {type(exc).__name__}: {str(exc)[:160]}")
        return []


def num(x, default: float = 0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def overlap(a0: int, a1: int, intervals: list[tuple[int, int]]) -> int:
    total = 0
    for b0, b1 in intervals:
        lo, hi = max(a0, b0), min(a1, b1)
        if hi > lo:
            total += hi - lo
    return total


def tw_avg(points: list[tuple[int, float]], windows: list[tuple[int, int]]) -> float:
    """Time-weighted mean of a step function inside windows (sample-hold)."""
    if not points or not windows:
        return 0.0
    points.sort()
    total_w = 0
    acc = 0.0
    for w0, w1 in windows:
        if w1 <= w0:
            continue
        # value in effect at w0 = last sample <= w0
        cur = None
        for ts, v in points:
            if ts <= w0:
                cur = (ts, v)
            else:
                break
        if cur is None:
            cur = points[0]
        seg_start = w0
        for ts, v in points:
            if ts <= w0:
                continue
            if ts >= w1:
                break
            acc += cur[1] * (ts - seg_start)
            total_w += ts - seg_start
            cur = (ts, v)
            seg_start = ts
        acc += cur[1] * (w1 - seg_start)
        total_w += w1 - seg_start
    return acc / total_w if total_w else 0.0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    trace = Path(argv[1])
    if not trace.is_file():
        print(f"missing trace: {trace}")
        return 2
    print(f"trace = {trace}")

    print("\n[1] UnityMain candidates (running share decides the real one)")
    rows = q(trace, "SELECT t.utid AS utid, t.tid AS tid, COUNT(*) AS rows, "
                    "SUM(CASE WHEN ts.state IN ('Running','R','R+') THEN ts.dur ELSE 0 END) AS run_ns "
                    "FROM thread t JOIN thread_state ts ON ts.utid = t.utid "
                    "WHERE t.name = 'UnityMain' GROUP BY t.utid ORDER BY run_ns DESC", "unitymain")
    utid = None
    for r in rows:
        print(f"    utid={r.get('utid')} tid={r.get('tid')} rows={r.get('rows')} "
              f"run={num(r.get('run_ns')) / 1e6:.0f}ms")
    if rows:
        utid = int(num(rows[0].get("utid")))
    if len(rows) > 1:
        print(f"    -> 采用 utid={utid}（调度最多），其余视为停驻线程，不参与统计")
    if utid is None:
        print("    no UnityMain thread")
        return 1

    print("\n[2] frames")
    rows = q(trace, "WITH f AS (SELECT c.ts AS ts, LEAD(c.ts) OVER (ORDER BY c.ts) - c.ts AS d "
                    "FROM counter c JOIN counter_track ct ON c.track_id = ct.id "
                    "WHERE ct.name = 'fs.frame') SELECT ts, d FROM f WHERE d > 0", "frames")
    frames = [(int(num(r.get("ts"))), int(num(r.get("d")))) for r in rows]
    if not frames:
        print("    no fs.frame")
        return 1
    durs = [d for _, d in frames]
    median = statistics.median(durs)
    thr = max(BUDGET_NS, LONG_FACTOR * median)
    long_frames = [(ts, ts + d) for ts, d in frames if d > thr]
    normal_frames = [(ts, ts + d) for ts, d in frames if d <= thr]
    print(f"    n={len(frames)} median={median / 1e6:.2f}ms long={len(long_frames)} "
          f"(>{thr / 1e6:.2f}ms) normal={len(normal_frames)}")

    print(f"\n[3] main-thread (utid={utid}) states in long vs normal frames")
    rows = q(trace, f"SELECT ts.ts AS ts, ts.dur AS dur, ts.state AS state, COALESCE(w.name, '') AS waker "
                    f"FROM thread_state ts LEFT JOIN thread w ON ts.waker_utid = w.utid "
                    f"WHERE ts.utid = {utid} AND ts.dur > 0", "states")
    states = [(int(num(r.get("ts"))), int(num(r.get("dur"))), str(r.get("state") or ""),
               str(r.get("waker") or "").strip()) for r in rows]

    def share(intervals: list[tuple[int, int]]) -> dict[str, float]:
        total = sum(b - a for a, b in intervals) or 1
        acc = {"running": 0.0, "runnable": 0.0, "blocked": 0.0}
        for ts, dur, state, _w in states:
            ov = overlap(ts, ts + dur, intervals)
            if not ov:
                continue
            if state in RUNNING_STATES:
                acc["running"] += ov
            elif state in RUNNABLE_STATES:
                acc["runnable"] += ov
            elif state in BLOCKED_STATES:
                acc["blocked"] += ov
        return {k: v / total for k, v in acc.items()}

    for label, wins in (("long", long_frames), ("normal", normal_frames)):
        s = share(wins)
        print(f"    {label:6s} running={s['running']:.1%} runnable={s['runnable']:.1%} "
              f"blocked={s['blocked']:.1%}")

    print("\n[3b] waker of blocked states overlapping long frames (top 8)")
    wk: dict[str, int] = {}
    for ts, dur, state, w in states:
        if state not in BLOCKED_STATES:
            continue
        ov = overlap(ts, ts + dur, long_frames)
        if ov <= 0:
            continue
        key = w if w and w.upper() != "NULL" else "[NULL]"
        wk[key] = wk.get(key, 0) + ov
    tot = sum(wk.values()) or 1
    for name, ns in sorted(wk.items(), key=lambda kv: -kv[1])[:8]:
        print(f"    {ns / 1e6:8.1f}ms {ns / tot:6.1%}  {name}")

    print("\n[4] candidate slices: coverage of long frames vs normal frames")
    rows = q(trace, f"SELECT s.name AS name, s.ts AS ts, s.dur AS dur FROM slice s WHERE {SLICE_WHERE}",
             "candidate slices")
    by_name: dict[str, list[tuple[int, int]]] = {}
    for r in rows:
        dur = int(num(r.get("dur")))
        if dur <= 0:
            continue
        by_name.setdefault(str(r.get("name")), []).append((int(num(r.get("ts"))), int(num(r.get("ts"))) + dur))

    long_total = sum(b - a for a, b in long_frames) or 1
    normal_total = sum(b - a for a, b in normal_frames) or 1
    scored = []
    for name, ivs in by_name.items():
        cov_l = sum(overlap(a, b, ivs) for a, b in long_frames) / long_total
        cov_n = sum(overlap(a, b, ivs) for a, b in normal_frames) / normal_total
        scored.append((cov_l, cov_n, len(ivs), name))
    for cov_l, cov_n, n, name in sorted(scored, reverse=True)[:14]:
        flag = "  <== long-frame specific" if cov_l > 0.3 and cov_l > 2 * cov_n else ""
        print(f"    long={cov_l:6.1%} normal={cov_n:6.1%} x{n:<5} {name}{flag}")

    print("\n[5] counters: long vs normal (time-weighted)")
    rows = q(trace, "SELECT ct.name AS name, c.ts AS ts, c.value AS value "
                    "FROM counter c JOIN counter_track ct ON c.track_id = ct.id "
                    "WHERE ct.name IN ('gpufreq', 'RenderRate')", "counters")
    pts: dict[str, list[tuple[int, float]]] = {}
    for r in rows:
        pts.setdefault(str(r.get("name")), []).append((int(num(r.get("ts"))), num(r.get("value"))))
    for name, series in pts.items():
        l = tw_avg(list(series), long_frames)
        n = tw_avg(list(series), normal_frames)
        print(f"    {name}: long={l:.0f} normal={n:.0f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
