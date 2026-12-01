"""Trace health check: which signals exist in the current captures.

Uses the SAME trace_processor_shell.exe as the pipeline (no `pip install perfetto`).

用法（PowerShell / cmd 均可，单个或通配多个）：
  python scripts\\trace_health.py data\\sessions\\vivo_current_r1_20261129_012345\\system.perfetto-trace
  python scripts\\trace_health.py data\\sessions\\vivo_current_r1_*/system.perfetto-trace

输出段落：
  [A] blocked_function / waker_utid 是否存在（thread_state 与 sched 两张表）
  [B] thread_state.state 取值分布
  [C] 同名 UnityMain 线程数（验证长帧等待 >100% 的重复计数）
  [D] UnityMain slice 名直方图（Gfx.WaitForPresent 是真没有还是名字不同）
  [E] 全局含 Gfx/Wait/Present 的 slice 名
  [F] counter_track 名（有没有 cpu_freq / gpu）
  [G] fs.frame 时长 vsync 量化
  [H] 渲染线程 Running 占比（整段口径）
  [I] stats: clock_sync / dropped
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.ingest.paths import TRACE_PROCESSOR  # noqa: E402
from perf_agent.ingest.trace_processor import query_csv  # noqa: E402


def q(trace: Path, sql: str, label: str) -> list[dict[str, str]]:
    try:
        return query_csv(trace, sql)
    except Exception as exc:  # noqa: BLE001
        print(f"  [skip] {label}: {type(exc).__name__}: {str(exc)[:160]}")
        return []


def f(x, default: float = 0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def pct(a: float, b: float) -> str:
    return f"{100.0 * a / b:.1f}%" if b else "n/a"


def probe(trace: Path) -> None:
    print(f"\n{'#' * 16} {trace.name} {'#' * 16}")
    print(f"  tp = {TRACE_PROCESSOR}")

    print("  [A] signal fields")
    for row in q(trace, "SELECT COUNT(*) AS total, "
                        "SUM(CASE WHEN blocked_function IS NOT NULL AND blocked_function != '' THEN 1 ELSE 0 END) AS bf, "
                        "SUM(CASE WHEN waker_utid IS NOT NULL THEN 1 ELSE 0 END) AS wk "
                        "FROM thread_state", "thread_state"):
        tot, bf, wk = f(row.get("total")), f(row.get("bf")), f(row.get("wk"))
        print(f"    thread_state rows={int(tot)}  blocked_function non-null={int(bf)} ({pct(bf, tot)})"
              f"  waker_utid non-null={int(wk)} ({pct(wk, tot)})")
    for row in q(trace, "SELECT COUNT(*) AS total, "
                        "SUM(CASE WHEN waker_utid IS NOT NULL THEN 1 ELSE 0 END) AS wk "
                        "FROM sched", "sched"):
        tot, wk = f(row.get("total")), f(row.get("wk"))
        print(f"    sched rows={int(tot)}  waker_utid non-null={int(wk)} ({pct(wk, tot)})"
              f"  <-- non-zero here means data exists, our SQL reads the wrong table")
    for row in q(trace, "SELECT blocked_function AS bf, COUNT(*) AS c FROM thread_state "
                        "WHERE blocked_function IS NOT NULL GROUP BY bf ORDER BY c DESC LIMIT 5",
                 "blocked_function hist"):
        print(f"    blocked_function: {row.get('bf')} x{row.get('c')}")

    print("  [B] thread_state.state values")
    for row in q(trace, "SELECT state, COUNT(*) AS c FROM thread_state GROUP BY state "
                        "ORDER BY c DESC LIMIT 8", "state"):
        print(f"    {row.get('state')!r} x{row.get('c')}")

    print("  [C] threads named UnityMain")
    rows = q(trace, "SELECT t.utid AS utid, t.tid AS tid, t.upid AS upid, "
                    "COALESCE(p.name, '') AS pname, COUNT(ts.utid) AS rows, "
                    "ROUND(SUM(ts.dur) / 1e6, 1) AS ms "
                    "FROM thread t "
                    "LEFT JOIN process p ON t.upid = p.upid "
                    "LEFT JOIN thread_state ts ON ts.utid = t.utid "
                    "WHERE t.name = 'UnityMain' GROUP BY t.utid", "unitymain")
    if not rows:
        print("    (none)")
    for row in rows:
        print(f"    utid={row.get('utid')} tid={row.get('tid')} upid={row.get('upid')} "
              f"proc={row.get('pname')!r} state_rows={row.get('rows')} state_ms={row.get('ms')}")
    if len(rows) > 1:
        print("    !! multiple UnityMain threads -> double counting source for >100% wait ratio")

    print("  [D] UnityMain slice names (top by total ms)")
    rows = q(trace, "SELECT s.name AS name, COUNT(*) AS n, ROUND(SUM(s.dur) / 1e6, 1) AS ms "
                    "FROM slice s JOIN thread_track tt ON s.track_id = tt.id "
                    "JOIN thread t ON tt.utid = t.utid "
                    "WHERE t.name = 'UnityMain' AND s.dur > 0 "
                    "GROUP BY s.name ORDER BY ms DESC LIMIT 40", "unitymain slices")
    if not rows:
        print("    (none) -> atrace does not cover Unity, or thread name differs")
    for row in rows:
        print(f"    {row.get('ms'):>10} ms  x{row.get('n'):<6} {row.get('name')}")

    print("  [E] slices matching Gfx/Wait/Present (any thread)")
    rows = q(trace, "SELECT name, COUNT(*) AS n FROM slice "
                    "WHERE name LIKE 'Gfx%' OR name LIKE '%Wait%' OR name LIKE '%Present%' "
                    "GROUP BY name ORDER BY n DESC LIMIT 30", "gfx slices")
    if not rows:
        print("    (none) -> markers really absent (stripped build or atrace category off)")
    for row in rows:
        print(f"    x{row.get('n'):<7} {row.get('name')}")

    print("  [F] counter_track names")
    rows = q(trace, "SELECT ct.name AS name, COUNT(*) AS c "
                    "FROM counter c JOIN counter_track ct ON c.track_id = ct.id "
                    "GROUP BY ct.name ORDER BY c DESC LIMIT 60", "counters")
    for row in rows:
        print(f"    x{row.get('c'):<7} {row.get('name')}")

    print("  [G] frame duration / 8.33ms quantization")
    rows = q(trace, "WITH f AS (SELECT c.ts AS ts, LEAD(c.ts) OVER (ORDER BY c.ts) - c.ts AS d "
                    "FROM counter c JOIN counter_track ct ON c.track_id = ct.id "
                    "WHERE ct.name = 'fs.frame') "
                    "SELECT ROUND(d / 1e6 / 8.33, 0) AS units, COUNT(*) AS n, "
                    "ROUND(AVG(d) / 1e6, 2) AS avg_ms, ROUND(MIN(d) / 1e6, 2) AS min_ms, "
                    "ROUND(MAX(d) / 1e6, 2) AS max_ms "
                    "FROM f WHERE d > 0 AND d < 200e6 GROUP BY units ORDER BY n DESC LIMIT 10", "vsync")
    if not rows:
        print("    (none) -> fs.frame counter missing")
    for row in rows:
        print(f"    units={row.get('units')} n={row.get('n')} "
              f"avg={row.get('avg_ms')}ms min={row.get('min_ms')} max={row.get('max_ms')}")

    print("  [H] render threads running ratio (whole capture)")
    rows = q(trace, "SELECT t.name AS name, ROUND(SUM(ts.dur) / 1e6, 1) AS total_ms, "
                    "ROUND(SUM(CASE WHEN ts.state = 'Running' THEN ts.dur ELSE 0 END) / 1e6, 1) AS run_ms, "
                    "ROUND(SUM(CASE WHEN ts.state IN ('S', 'Sleeping') THEN ts.dur ELSE 0 END) / 1e6, 1) AS sleep_ms "
                    "FROM thread_state ts JOIN thread t ON ts.utid = t.utid "
                    "WHERE t.name LIKE 'UnityGfxDevice%' OR t.name LIKE '%GfxDevice%' "
                    "OR t.name LIKE 'RenderThread%' "
                    "GROUP BY t.name", "render threads")
    if not rows:
        print("    (none) -> render thread name not matched")
    for row in rows:
        tot, run, slp = f(row.get("total_ms")), f(row.get("run_ms")), f(row.get("sleep_ms"))
        print(f"    {row.get('name')}: total={tot}ms run={pct(run, tot)} sleep={pct(slp, tot)}")

    print("  [I] stats (clock_sync / dropped)")
    rows = q(trace, "SELECT name, value, severity FROM stats "
                    "WHERE (name LIKE '%clock_sync%' OR name LIKE '%dropped%') AND value > 0 "
                    "ORDER BY value DESC LIMIT 12", "stats")
    if not rows:
        print("    (clean)")
    for row in rows:
        print(f"    {row.get('name')} = {row.get('value')} ({row.get('severity')})")

    print("  [J] GPU counters in trace (参考文档 A4：GPU 优先进 Perfetto)")
    rows = q(trace, "SELECT COUNT(*) AS n FROM gpu_counter_track", "gpu_counter")
    n_gpu = f(rows[0].get("n")) if rows else 0.0
    if n_gpu > 0:
        print(f"    gpu_counter_track = {n_gpu:.0f} (GPU 计数器已进 trace)")
    else:
        print("    gpu_counter_track = 0 (无 gpu.counters 数据源；GPU 数据需用外部 CSV 或加数据源重采)")

    print("  [K] CPU profile samples in trace (perf.data 是否已导入)")
    rows = q(trace, "SELECT COUNT(*) AS n FROM cpu_profile_stack_sample", "cpu_profile")
    n_prof = f(rows[0].get("n")) if rows else 0.0
    if n_prof > 0:
        print(f"    cpu_profile_stack_sample = {n_prof:.0f} (可按窗口统计脚本/GC)")
    else:
        print("    cpu_profile_stack_sample = 0 (perf.data 未导入；用 simpleperf dump 生成 proto 后由外壳按窗口统计)")


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    if not TRACE_PROCESSOR.exists():
        print(f"trace_processor missing: {TRACE_PROCESSOR}")
        return 2
    paths: list[Path] = []
    for a in argv[1:]:
        p = Path(a)
        if p.is_file():
            paths.append(p)
        else:
            paths.extend(sorted(Path().glob(a)))
    if not paths:
        print("no trace matched")
        return 2
    for p in paths:
        try:
            probe(p)
        except Exception as exc:  # noqa: BLE001
            print(f"  !! {p}: {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
