from __future__ import annotations

from perf_agent.models import Branch, SessionMetrics, SuspiciousRange
from perf_agent.shell.compare import RegressionFlag

# Primary Unity-style waits (doc + production).
WAIT_PRESENT_MIN = 0.35
WAIT_COMMANDS_MIN = 0.25
LOADING_OVERLAP_MIN = 0.20
RUNNABLE_MIN = 0.30
SHADER_COMPILE_MIN = 0.08
IO_WAIT_MIN = 0.15
MEMORY_PRESSURE_MIN = 0.70
CPU_FREQ_THROTTLE = 0.85
PRESENT_IDLE_MIN = 0.40  # pacing/vsync wait without being fill-bound
SUBSYSTEM_LIFT = 1.5  # physics/anim/ui/net vs baseline
ALLOC_LIFT_KB = 64.0
GPU_BUSY_MIN = 85.0  # Snapdragon GPU % Busy that means "GPU is the wall"
GPU_BUSY_DELTA = 10.0  # how much Busy must climb vs baseline to count
GPU_FREQ_THROTTLE = 0.90  # gpu_freq_min_during collapse ratio => throttle, not content
LONG_WAIT_MIN = 0.45  # 长帧内主线程等待占比：超过它算"长帧主要在等"
LONG_WAIT_LIFT = 0.05  # 且要比基线高出这个量才算回归
LONG_GPU_WAIT_MIN = 0.35  # 等待里被 GPU/呈现唤醒解释的部分
PRESENT_PIPELINE_MIN = 0.50  # 长帧内呈现链路（swappy queuePresent/waitUntil）覆盖率下限
DC_LIFT_FACTOR = 1.5  # draw call 相对基线的倍数
DC_LIFT_MIN = 100.0  # 且绝对增量至少这么多，避免小底噪

LOADING_TOP_TOKENS = (
    "Loading",
    "ReadObject",
    "LoadScene",
    "AsyncUpload",
    "Resources.Load",
    "Shader.Parse",
    "Shader.Create",
    "Compile",
    "Instantiate",
)


def _pick_representative_pair(
    sessions: list[SessionMetrics],
    device: str,
    segment: str,
    deviant_ids: list[str],
) -> tuple[SessionMetrics, SessionMetrics]:
    """Pick pair closest to median regression magnitude (not absolute worst)."""
    bases = [
        s
        for s in sessions
        if s.device == device
        and s.version == "baseline"
        and s.scene_segment == segment
        and s.usable
    ]
    curs = [
        s
        for s in sessions
        if s.device == device
        and s.version == "current"
        and s.scene_segment == segment
        and s.usable
        and (s.session_id in deviant_ids or not deviant_ids)
    ]
    if not bases or not curs:
        raise ValueError(f"no pair for {device}/{segment}")

    base_ref = sorted(bases, key=lambda s: s.session_id)[len(bases) // 2]
    lifts = []
    for c in curs:
        suffix = "".join(ch for ch in c.session_id if ch.isdigit()) or "1"
        matched = next(
            (b for b in bases if "".join(ch for ch in b.session_id if ch.isdigit()) == suffix),
            base_ref,
        )
        lifts.append((abs(c.over_budget_ratio - matched.over_budget_ratio), matched, c))
    lifts.sort(key=lambda x: x[0])
    mid = lifts[len(lifts) // 2]
    return mid[1], mid[2]


def _loading_top_hit(current: SessionMetrics) -> bool:
    tops = " ".join(f.get("name", "") for f in current.top_functions)
    return any(tok in tops for tok in LOADING_TOP_TOKENS)


def _lift(cur: float, base: float, *, min_base: float = 0.05) -> bool:
    if base <= min_base:
        return cur >= min_base * SUBSYSTEM_LIFT and cur > base
    return cur > base * SUBSYSTEM_LIFT


def _present_pipeline_hint(current: SessionMetrics) -> str:
    """若 Present 管线延迟已测量，附加 pacing / GPU / 背压细分。"""
    if not current.present_pipeline_measured:
        return ""
    cls = (current.present_pipeline_class or "").strip()
    detail = (
        f"GPU completion={current.present_gpu_completion_ms:.1f}ms，"
        f"PendingRelease={current.present_pending_release_ms:.1f}ms，"
        f"QueuedBuffer={current.present_queued_buffer_ms:.1f}ms"
    )
    if cls == "pacing":
        return f"；Present 管线={cls}（{detail}，偏 Swappy/VSync pacing）"
    if cls == "gpu_bound":
        return f"；Present 管线={cls}（{detail}，GPU 完成偏晚）"
    if cls == "queue_backpressure":
        return f"；Present 管线={cls}（{detail}，swapchain/队列背压）"
    if cls and cls != "unavailable":
        return f"；Present 管线={cls}（{detail}）"
    return ""


def route_branch(current: SessionMetrics, baseline: SessionMetrics) -> tuple[Branch, str]:
    """
    Broad production router → one manual.

    Priority (hitch/system before sustained GPU when signals conflict strongly):
      0. Explicit thermal / hard freq collapse → Scheduler (retest)
      1. Shader compile / loading overlap / IO hitch → Loading
      2. WaitForPresent (and not pure present-idle pacing) → GPU
      3. WaitForCommands → CPU
      4. Memory pressure → Scheduler (may hand off to CPU.gc inside manual)
      5. Runnable starve / freq soft throttle → Scheduler
      6. Secondary CPU: GC, script, physics, anim, UI, net, alloc
      7. Present-idle pacing with low GPU work → GPU manual (vsync subsection)
      8. Default Scheduler review
    """
    # 0) 热/降频：频率受限优先（越打越卡常是热墙/功耗墙，不是代码回归）。
    #    信号来自本机 atrace freq 的 cpufreq/gpufreq，不依赖 PerfDog。
    if current.thermal_throttled:
        return (
            Branch.SCHEDULER,
            f"热/降频：cpu_freq_ratio={current.cpu_freq_ratio:.2f}"
            f"（基线 {baseline.cpu_freq_ratio:.2f}），频率下降且仍重负载"
            "→ 先降温/重测对照，勿当代码回归硬解 → Scheduler 分支",
        )
    if current.cpu_freq_ratio < CPU_FREQ_THROTTLE and (
        current.cpu_freq_ratio <= baseline.cpu_freq_ratio - 0.05
    ):
        return (
            Branch.SCHEDULER,
            f"cpu_freq_ratio={current.cpu_freq_ratio:.2f}"
            f"（基线 {baseline.cpu_freq_ratio:.2f}）明显下降，频率受限"
            "→ 先排除热/功耗墙 → Scheduler 分支",
        )

    # 1) Hitch class: compile / load / IO
    if current.shader_compile_ratio >= SHADER_COMPILE_MIN and (
        current.shader_compile_ratio >= baseline.shader_compile_ratio + 0.03
    ):
        return (
            Branch.LOADING,
            f"shader_compile_ratio={current.shader_compile_ratio:.0%}"
            f"（基线 {baseline.shader_compile_ratio:.0%}）→ 运行时编译卡顿 → Loading 分支",
        )

    loading_by_ratio = current.loading_overlap_ratio >= LOADING_OVERLAP_MIN
    loading_by_top = _loading_top_hit(current)
    if (loading_by_ratio or loading_by_top) and (
        current.loading_overlap_ratio >= baseline.loading_overlap_ratio or loading_by_top
    ):
        why = (
            f"loading_overlap_ratio={current.loading_overlap_ratio:.0%}"
            if loading_by_ratio
            else "热点含 Load/Shader/Instantiate 等"
        )
        return Branch.LOADING, f"长帧与加载/流式重叠（{why}）→ Loading 分支"

    if current.io_wait_ratio >= IO_WAIT_MIN and current.io_wait_ratio >= baseline.io_wait_ratio:
        return (
            Branch.LOADING,
            f"io_wait_ratio={current.io_wait_ratio:.0%}"
            f"（基线 {baseline.io_wait_ratio:.0%}）→ IO 等待 → Loading 分支",
        )

    # 2) FsProbe render counters can identify GPU content regressions even when
    #    release builds have no Gfx.WaitForPresent slices.
    particles_lift = (
        current.particles >= max(baseline.particles * 1.5, baseline.particles + 500)
        and current.particles > 0
    )
    setpass_lift = (
        current.setpass >= max(baseline.setpass * 1.5, baseline.setpass + 50)
        and current.setpass > 0
    )
    # Snapdragon GPU % Busy: catches GPU-bound regressions that keep particle
    # counts flat (heavier shaders / higher resolution / overdraw).
    gpu_busy_up = (
        current.gpu_busy_avg_during >= GPU_BUSY_MIN
        and current.gpu_busy_avg_during
        >= baseline.gpu_busy_avg_during + GPU_BUSY_DELTA
    )
    if particles_lift or setpass_lift or gpu_busy_up:
        return (
            Branch.GPU,
            f"FsProbe 渲染计数器相对基线升高 "
            f"(particles {baseline.particles:.0f}→{current.particles:.0f}, "
            f"setpass {baseline.setpass:.0f}→{current.setpass:.0f}, "
            f"gpu_busy_during {baseline.gpu_busy_avg_during:.0f}%→"
            f"{current.gpu_busy_avg_during:.0f}%) → GPU 分支",
        )

    # 2b) Overdraw-class regression: draw call / batch doubling is the direct content signal,
    #     and it is the only one that survives release builds without WaitForPresent markers.
    dc_lift = (
        current.fs_dc_avg > 0
        and baseline.fs_dc_avg > 0
        and current.fs_dc_avg
        >= max(baseline.fs_dc_avg * DC_LIFT_FACTOR, baseline.fs_dc_avg + DC_LIFT_MIN)
    )
    long_gpu_wait = (
        current.long_frame_wait_ratio >= LONG_WAIT_MIN
        and current.long_frame_wait_ratio
        >= baseline.long_frame_wait_ratio + LONG_WAIT_LIFT
        and current.long_frame_wait_gpu_ratio >= LONG_GPU_WAIT_MIN
    )
    if dc_lift or long_gpu_wait:
        parts = []
        if dc_lift:
            parts.append(
                f"DrawCall {baseline.fs_dc_avg:.0f}→{current.fs_dc_avg:.0f}"
                f"（batches {baseline.fs_batches_avg:.0f}→{current.fs_batches_avg:.0f}）"
            )
        if long_gpu_wait:
            parts.append(
                f"长帧内主线程等待 {baseline.long_frame_wait_ratio:.0%}→"
                f"{current.long_frame_wait_ratio:.0%}，其中等 GPU/呈现 "
                f"{current.long_frame_wait_gpu_ratio:.0%}"
            )
        return (
            Branch.GPU,
            "；".join(parts) + " → GPU 分支（批次/填充变重，主线程在等出图）",
        )

    # 2c) Release 包没有 WaitForPresent marker、也没有可用 waker（sched_waking 的 waker 全 NULL）：
    #     用长帧内呈现链路（swappy queuePresent/waitUntil）覆盖率作为「在等呈现」的证据。
    long_present_wait = (
        current.long_frame_wait_ratio >= LONG_WAIT_MIN
        and current.long_frame_wait_ratio >= baseline.long_frame_wait_ratio + LONG_WAIT_LIFT
        and current.long_frame_wait_present_ratio >= PRESENT_PIPELINE_MIN
    )
    if long_present_wait:
        return (
            Branch.GPU,
            f"长帧内主线程等待 {baseline.long_frame_wait_ratio:.0%}→{current.long_frame_wait_ratio:.0%}，"
            f"其中呈现链路（swappy queuePresent/waitUntil）覆盖 "
            f"{current.long_frame_wait_present_ratio:.0%}"
            f"（正常帧 {current.long_frame_present_normal_ratio:.0%}）"
            f"{_present_pipeline_hint(current)}"
            "→ 帧节奏/呈现受限 → GPU 分支",
        )

    # 4) Main thread waiting on present/GPU
    #    If present_idle high and particles/setpass flat, still GPU manual (pacing subsection)
    if (
        current.wait_present_ratio >= WAIT_PRESENT_MIN
        and current.wait_present_ratio >= baseline.wait_present_ratio
    ):
        pipe = _present_pipeline_hint(current)
        if pipe:
            pace = pipe
        else:
            pace = (
                "；且 present_idle 高，需区分 VSync/pacing vs 真 GPU bound"
                if current.present_idle_ratio >= PRESENT_IDLE_MIN
                else ""
            )
        return (
            Branch.GPU,
            f"主线程 WaitForPresent 占帧比 {current.wait_present_ratio:.0%}"
            f"（基线 {baseline.wait_present_ratio:.0%}）→ 在等 GPU/呈现 → GPU 分支{pace}",
        )

    # 5) Render thread waiting on main
    if (
        current.wait_commands_ratio >= WAIT_COMMANDS_MIN
        and current.wait_commands_ratio >= baseline.wait_commands_ratio
    ):
        return (
            Branch.CPU,
            f"渲染线程 WaitForCommands 占帧比 {current.wait_commands_ratio:.0%}"
            f"（基线 {baseline.wait_commands_ratio:.0%}）→ 在等主线程 → CPU 分支",
        )

    # 6) Memory pressure (systemic)
    if current.memory_pressure >= MEMORY_PRESSURE_MIN and (
        current.memory_pressure >= baseline.memory_pressure + 0.1
    ):
        return (
            Branch.SCHEDULER,
            f"memory_pressure={current.memory_pressure:.2f}"
            f"（基线 {baseline.memory_pressure:.2f}）→ 内存压力 → Scheduler 分支",
        )

    # 7) Runnable / soft scheduling (not a session that is mostly unusable)
    if current.runnable_ratio >= RUNNABLE_MIN and (
        current.runnable_ratio >= baseline.runnable_ratio + 0.05
        or current.runnable_ratio >= 0.60
    ):
        return (
            Branch.SCHEDULER,
            f"线程 Runnable 占比 {current.runnable_ratio:.0%}"
            f"（基线 {baseline.runnable_ratio:.0%}）→ 调度/抢核 → Scheduler 分支",
        )

    # 8) Secondary CPU subsystem lifts
    if current.perf_measured and current.perf_gc_share > baseline.perf_gc_share + 0.05:
        return (
            Branch.CPU,
            f"超预算帧 GC 占比升高 {baseline.perf_gc_share:.0%}→{current.perf_gc_share:.0%}"
            "（逐帧归因）→ CPU 分支",
        )
    if current.alloc_kb_frame >= baseline.alloc_kb_frame + ALLOC_LIFT_KB:
        return (
            Branch.CPU,
            f"每帧分配 {baseline.alloc_kb_frame:.0f}→{current.alloc_kb_frame:.0f}KB → CPU 分支",
        )
    if current.perf_measured and _lift(
        current.perf_script_ms, baseline.perf_script_ms, min_base=0.5
    ):
        return (
            Branch.CPU,
            f"超预算帧脚本耗时升高 {baseline.perf_script_ms:.1f}→"
            f"{current.perf_script_ms:.1f}ms（逐帧归因）→ CPU 分支",
        )
    if _lift(current.physics_ms, baseline.physics_ms, min_base=0.3):
        return (
            Branch.CPU,
            f"物理耗时升高 {baseline.physics_ms:.1f}→{current.physics_ms:.1f}ms → CPU 分支",
        )
    if _lift(current.anim_ms, baseline.anim_ms, min_base=0.3):
        return (
            Branch.CPU,
            f"动画耗时升高 {baseline.anim_ms:.1f}→{current.anim_ms:.1f}ms → CPU 分支",
        )
    if _lift(current.ui_rebuild_ms, baseline.ui_rebuild_ms, min_base=0.3):
        return (
            Branch.CPU,
            f"UI 重建升高 {baseline.ui_rebuild_ms:.1f}→{current.ui_rebuild_ms:.1f}ms → CPU 分支",
        )
    if _lift(current.net_ms, baseline.net_ms, min_base=0.3):
        return (
            Branch.CPU,
            f"网络主线程耗时升高 {baseline.net_ms:.1f}→{current.net_ms:.1f}ms → CPU 分支",
        )

    # 9) Pacing-only hint (no strong WaitPresent threshold) → still GPU manual
    if current.present_idle_ratio >= PRESENT_IDLE_MIN and (
        current.present_idle_ratio >= baseline.present_idle_ratio + 0.1
    ):
        return (
            Branch.GPU,
            f"present_idle_ratio={current.present_idle_ratio:.0%} → 可能 VSync/帧节奏 → GPU 手册 pacing 小节",
        )

    return (
        Branch.SCHEDULER,
        "未命中强 Wait/加载/子系统信号 → Scheduler 分支做系统与误判复核",
    )


def build_suspicious_ranges(
    sessions: list[SessionMetrics],
    flags: list[RegressionFlag],
) -> list[SuspiciousRange]:
    """Stage 2+3: filter noise, then deep-dive candidates only."""
    ranges: list[SuspiciousRange] = []
    for flag in flags:
        if len(flag.sessions_deviating) == 1 and not flag.consistent:
            continue

        base, cur = _pick_representative_pair(
            sessions, flag.device, flag.scene_segment, flag.sessions_deviating
        )
        branch, hint = route_branch(cur, base)
        # 热/降频：硬判为降频的区间在外壳层热门槛拦截（见 pipeline），不进入代码下钻。
        thermal = "未发现热/降频信号"
        if cur.thermal_throttled:
            thermal = "当前局标记过热降频：先排除热/功耗竞争假设再深挖"
        elif cur.cpu_freq_ratio < CPU_FREQ_THROTTLE:
            thermal = f"cpu_freq_ratio={cur.cpu_freq_ratio:.2f} 偏低（结合负载复核）"
        ranges.append(
            SuspiciousRange(
                device=flag.device,
                scene_segment=flag.scene_segment,
                pair_id=f"{base.session_id}_vs_{cur.session_id}",
                baseline_session=base.session_id,
                current_session=cur.session_id,
                consistent_across_sessions=flag.consistent,
                thermal_note=thermal,
                data_usable=cur.usable and base.usable,
                triage_hint=hint,
                branch=branch,
                frame_budget_ms=cur.frame_budget_ms,
                delta_summary={
                    "over_budget_ratio_base": flag.baseline,
                    "over_budget_ratio_cur": flag.current,
                    "wait_present_ratio_cur": cur.wait_present_ratio,
                    "wait_commands_ratio_cur": cur.wait_commands_ratio,
                    "loading_overlap_ratio_cur": cur.loading_overlap_ratio,
                    "runnable_ratio_cur": cur.runnable_ratio,
                    "shader_compile_ratio_cur": cur.shader_compile_ratio,
                    "memory_pressure_cur": cur.memory_pressure,
                    "cpu_freq_ratio_cur": cur.cpu_freq_ratio,
                    "gpu_read_bw_during_delta": (
                        cur.gpu_read_bw_during - base.gpu_read_bw_during
                    ),
                    "setpass_delta": cur.setpass - base.setpass,
                    "particles_delta": cur.particles - base.particles,
                    "gc_ratio_delta": cur.perf_gc_share - base.perf_gc_share,
                    "script_ms_delta": cur.perf_script_ms - base.perf_script_ms,
                    "physics_ms_delta": cur.physics_ms - base.physics_ms,
                    "anim_ms_delta": cur.anim_ms - base.anim_ms,
                    "ui_rebuild_ms_delta": cur.ui_rebuild_ms - base.ui_rebuild_ms,
                },
            )
        )
    return ranges
