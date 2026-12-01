from __future__ import annotations

from typing import Any


def evaluate(
    *,
    unity_threads: int,
    frame_count: int,
    simpleperf: dict[str, Any],
    snapdragon: dict[str, Any] | None,
    clock_hit_rate: float | None,
    clock_stats_blocking: list[dict[str, Any]] | None = None,
    perf_measured: bool = False,
    perf_symbol_coverage: float | None = None,
    symbol_coverage_min: float = 0.5,
    min_samples: int = 200,
) -> dict[str, Any]:
    reasons: list[str] = []
    if unity_threads <= 0:
        reasons.append("trace 中没有 UnityMain/UnityGfx（进程名未入库或环形缓冲把游戏冲掉了）")
    if frame_count <= 0:
        reasons.append("没有帧窗口（无 PlayerLoop / FrameTimeline / Choreographer）")
    samples = int(simpleperf.get("samples") or 0)
    if samples < min_samples:
        reasons.append(f"simpleperf 样本过少 ({samples} < {min_samples})")
    if simpleperf.get("ok") and not simpleperf.get("has_il2cpp") and not simpleperf.get("has_unity"):
        reasons.append("simpleperf 未采到 libil2cpp/libunity（多半采到了 ART/错误进程）")
    # simpleperf 默认用 CLOCK_MONOTONIC，已通过 Perfetto 的 clock_snapshot 换算到 BOOTTIME，
    # 故 monotonic 视为已对齐；只有无法换算的未知时钟才告警。
    _clockid = simpleperf.get("clockid")
    if _clockid not in (None, "unknown", "boottime", "monotonic"):
        reasons.append(f"simpleperf clockid={_clockid} 不是 boottime/monotonic，跨源可能对不齐")
    if clock_hit_rate is not None and clock_hit_rate < 0.99:
        reasons.append(f"simpleperf∩sched hit_rate={clock_hit_rate:.3f} < 0.99")
    if clock_stats_blocking:
        names = ", ".join(str(i.get("name")) for i in clock_stats_blocking[:3])
        reasons.append(f"stats 时钟对齐错误: {names}（clock_sync/负时间戳丢弃）")
    if perf_measured and (perf_symbol_coverage is None or perf_symbol_coverage < symbol_coverage_min):
        cov = 0.0 if perf_symbol_coverage is None else perf_symbol_coverage
        reasons.append(
            f"正式包未配符号：perf 符号覆盖仅 {cov:.0%}（<{symbol_coverage_min:.0%}），"
            "函数退化成地址无法归因到 C# 方法；请补 symbols.zip / lib*.sym.so 后重新符号化或重采"
        )
    if snapdragon is not None and snapdragon.get("ok") and snapdragon.get("freq_only"):
        reasons.append("Snapdragon CSV 只有频率、没有 Busy/带宽，不够做 GPU 根因")
    usable = len(reasons) == 0
    return {
        "usable": usable,
        "reasons": reasons,
        "unity_threads": unity_threads,
        "frame_count": frame_count,
        "simpleperf_samples": samples,
    }
