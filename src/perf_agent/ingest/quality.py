from __future__ import annotations

from typing import Any

# 两条「应用帧」来源才算真·应用帧口径；其余是显示侧降级来源。
_APP_FRAME_SOURCES = frozenset({"unity_playerloop", "fs.frame"})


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
    frame_source: str = "",
    device: str = "",
) -> dict[str, Any]:
    """判定一局数据是否「够格」支撑掉帧根因结论。

    reasons = 硬性拒绝（决定 usable=False，结论不可信）；
    warnings = 软性提示（数据可用但口径降级，结论要写清边界）。
    两条都进 notes，但只有 reasons 影响可用性判定。
    """
    reasons: list[str] = []
    warnings: list[str] = []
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
    if snapdragon is not None and snapdragon.get("ok") and snapdragon.get("freq_only"):
        reasons.append("Snapdragon CSV 只有频率、没有 Busy/带宽，不够做 GPU 根因")

    # ── 软告警：可用但口径降级，结论必须写清边界 ──
    # 符号覆盖不足：仍可做 Present/GPU/DC/等待态对比；函数级 / GC 归因由内核软降级。
    if perf_measured and (perf_symbol_coverage is None or perf_symbol_coverage < symbol_coverage_min):
        cov = 0.0 if perf_symbol_coverage is None else perf_symbol_coverage
        warnings.append(
            f"正式包未配符号：perf 符号覆盖仅 {cov:.0%}（<{symbol_coverage_min:.0%}），"
            "函数退化成地址 → 函数级/GC 不可判；Present/GPU/渲染计数仍可用。"
            "请补与 Build ID 匹配的 symbols.zip / lib*.sym.so 后重新符号化"
        )
    if perf_measured and clock_hit_rate is None:
        warnings.append(
            "simpleperf∩sched 命中率无法计算（trace 缺 UnityMain Running 区间）："
            "样本能否落到正确帧无法自检，跨源对齐结论需谨慎"
        )
    if frame_source and frame_source not in _APP_FRAME_SOURCES:
        warnings.append(
            f"帧窗口来源={frame_source}（显示侧 FrameTimeline，非应用帧 PlayerLoop/fs.frame）："
            "帧时长口径与采集无关但偏「显示呈现」，长帧归因需注明来源"
        )
    if not frame_source:
        warnings.append("帧窗口来源未知（未标注 frame_source）：无法确认是应用帧还是显示帧")
    if str(device).strip().lower() in ("", "unknown"):
        warnings.append("device 未标注：无法确认 6 局同机、也无法按机型分档，跨局配对可能失真")

    usable = len(reasons) == 0
    return {
        "usable": usable,
        "reasons": reasons,
        "warnings": warnings,
        "unity_threads": unity_threads,
        "frame_count": frame_count,
        "simpleperf_samples": samples,
    }
