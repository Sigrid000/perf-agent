"""A7 校准：从一次标定 trace 测出``渲染统计相对逻辑帧``的真实偏移。

流程（配合 BossRoom 的 FsDcCalibration 探针）：

1. 探针在逻辑帧 S 注入 N 个物体，并在 fs.calib 计数器轨上打一个边沿（值 = N）。
2. 这些物体在帧 S 被渲染，其渲染统计要到「帧 S+offset」的采样点才可读到，
   于是 fs.dc 在帧 J = S+offset 处跳升约 N。
3. 所以 offset = J − S。

用法：
    python -m perf_agent.ingest.fs_calibrate <trace 路径> [--spawn-frame K]

若 trace 里没有 fs.calib 标记（旧包），可用 --spawn-frame 直接给出注入帧 S，
脚本改用在 S 之后首次检测到的 dc 跳升来求 J。
"""

from __future__ import annotations

import argparse
import statistics
import sys
from bisect import bisect_right
from pathlib import Path
from typing import Any

from perf_agent.ingest.paths import PACKAGE, TRACE_PROCESSOR
from perf_agent.ingest.reduce import (
    _fs_counter_series,
    _get_trace_frames,
)
from perf_agent.ingest.trace_processor import TraceProcessorError


def _frame_index(starts: list[int], ts: int) -> int:
    if not starts:
        return -1
    idx = bisect_right(starts, ts) - 1
    return max(0, min(idx, len(starts) - 1))


def measure_fs_dc_offset(
    trace: Path,
    *,
    tp: Path | None = None,
    spawn_frame: int | None = None,
) -> dict[str, Any]:
    """返回 {ok, offset, offset_source, spawn_frame, jump_frame, object_count, ...}。"""
    tp = Path(tp or TRACE_PROCESSOR)
    trace = Path(trace)
    if not trace.exists():
        return {"ok": False, "error": f"trace not found: {trace}"}

    try:
        frames, _threads, source, _fs = _get_trace_frames(trace, PACKAGE, tp)
    except TraceProcessorError as exc:
        return {"ok": False, "error": f"trace_processor failed: {exc}"}
    if len(frames) < 10:
        return {"ok": False, "error": f"帧窗口不足（{len(frames)}），无法标定"}
    starts = [f.ts_ns for f in frames]

    # 1) 定位注入帧 S：优先用 fs.calib 边沿，否则用 --spawn-frame。
    object_count = 0
    spawn_ts: int | None = None
    calib = _fs_counter_series(trace, ["fs.calib"], tp=tp)
    prev = -1.0
    for ts, sample in calib:
        v = sample.get("fs.calib", -1.0)
        if v > 0 and prev <= 0:
            spawn_ts = ts
            object_count = int(v)
            break
        prev = v

    if spawn_ts is not None:
        spawn_idx = _frame_index(starts, spawn_ts)
        spawn_source = "fs.calib-marker"
    elif spawn_frame is not None:
        spawn_idx = max(0, min(int(spawn_frame), len(frames) - 1))
        spawn_source = "arg--spawn-frame"
    else:
        return {
            "ok": False,
            "error": "trace 无 fs.calib 标记；请传 --spawn-frame（注入帧号）",
            "frame_source": source,
        }

    # 2) dc 基线：注入帧之前的样本中位数。
    dc_series = _fs_counter_series(trace, ["fs.dc"], tp=tp)
    if not dc_series:
        return {"ok": False, "error": "trace 无 fs.dc 计数器，无法标定", "frame_source": source}
    dc_before = [
        s.get("fs.dc", 0.0)
        for ts, s in dc_series
        if _frame_index(starts, ts) < spawn_idx
    ]
    baseline = statistics.median(dc_before) if dc_before else 0.0
    # 跳升门限：注入量的一半，但至少 20 draw calls，避免噪声误判。
    threshold = max(0.5 * object_count if object_count else 0.0, 20.0)

    # 3) 找注入帧之后第一个「dc 相对��线跳升超过门限」的采样，其所在帧 = J。
    jump_idx = -1
    jump_dc = 0.0
    for ts, sample in dc_series:
        fi = _frame_index(starts, ts)
        if fi <= spawn_idx:
            continue
        dc = sample.get("fs.dc", 0.0)
        if dc - baseline >= threshold:
            jump_idx = fi
            jump_dc = dc
            break
    if jump_idx < 0:
        return {
            "ok": False,
            "error": "注入帧之后未检测到 dc 跳升（注入量过小或未上屏）",
            "frame_source": source,
            "spawn_frame": spawn_idx,
            "object_count": object_count,
            "baseline_dc": baseline,
        }

    offset = jump_idx - spawn_idx
    return {
        "ok": True,
        "offset": offset,
        "offset_source": spawn_source,
        "frame_source": source,
        "spawn_frame": spawn_idx,
        "jump_frame": jump_idx,
        "object_count": object_count,
        "baseline_dc": baseline,
        "jump_dc": jump_dc,
        "jump_delta": jump_dc - baseline,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="从标定 trace 测出 FsProbe 渲染统计相对逻辑帧的偏移（A7 校准）。"
    )
    parser.add_argument("trace", help="标定采集的 system.perfetto-trace 路径")
    parser.add_argument(
        "--spawn-frame",
        type=int,
        default=None,
        help="探针注入帧号（trace 无 fs.calib 标记时使用）",
    )
    parser.add_argument(
        "--tp",
        default=None,
        help="trace_processor_shell 路径（默认用配置里的）",
    )
    args = parser.parse_args(argv)

    result = measure_fs_dc_offset(
        Path(args.trace),
        tp=Path(args.tp) if args.tp else None,
        spawn_frame=args.spawn_frame,
    )
    if not result.get("ok"):
        print(f"[失败] {result.get('error')}", file=sys.stderr)
        extra = {k: v for k, v in result.items() if k not in {"ok", "error"}}
        if extra:
            print(f"  诊断: {extra}", file=sys.stderr)
        return 1

    print("FsProbe 帧偏移标定结果")
    print(f"  帧窗口来源      : {result['frame_source']}")
    print(f"  注入帧 S        : {result['spawn_frame']}（来源 {result['offset_source']}）")
    print(f"  注入物体数      : {result['object_count']}")
    print(f"  dc 基线         : {result['baseline_dc']:.0f}")
    print(f"  dc 跳升帧 J     : {result['jump_frame']}  (dc≈{result['jump_dc']:.0f}, Δ≈{result['jump_delta']:.0f})")
    print(f"  ==> 偏移 offset = J - S = {result['offset']} 帧")
    print()
    print("回填配置：")
    print(f"  configs/project.yaml → fs_probe.frame_stat_offset_frames: {result['offset']}")
    print("  adb push fsprobe.cfg(+frame_stat_offset_frames=) 到 persistentDataPath 后重启(可选)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
