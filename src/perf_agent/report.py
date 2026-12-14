from __future__ import annotations

import re

from perf_agent.models import KernelResult
from perf_agent.models import Evidence, SuspiciousRange
from perf_agent.shell.pipeline import ShellResult


def _evidence_map(evidence: list[Evidence]) -> dict[str, Evidence]:
    return {e.evidence_id: e for e in evidence}


def fill_placeholders(template: str, evidence: list[Evidence]) -> str:
    """Report numbers filled by code, not by the model."""
    emap = _evidence_map(evidence)

    def repl(match: re.Match[str]) -> str:
        # {{ev_3.p95_ms}} or {{ev_3.gpu_read_bw_during}}
        body = match.group(1)
        if "." not in body:
            return match.group(0)
        eid, field = body.split(".", 1)
        ev = emap.get(eid)
        if not ev or field not in ev.numbers:
            return match.group(0)
        val = ev.numbers[field]
        return str(val)

    return re.sub(r"\{\{([a-zA-Z0-9_]+\.[a-zA-Z0-9_]+)\}\}", repl, template)


# 证据字段按查询语义组装报告行；不假设 ev_1/ev_2/ev_3 等固定证据 ID。
_METRIC_FIELDS: dict[str, list[tuple[str, str, str]]] = {
    "compare_wait_present": [
        ("WaitForPresent 占帧比", "base_wait_present_ratio", "wait_present_ratio"),
    ],
    "compare_wait_commands": [
        ("WaitForCommands 占帧比", "base_wait_commands_ratio", "wait_commands_ratio"),
    ],
    "compare_loading_overlap": [
        ("加载重叠比", "base_loading_overlap_ratio", "loading_overlap_ratio"),
    ],
    "compare_long_frame_wait": [
        ("长帧主线程等待占比", "base_long_frame_wait_ratio", "long_frame_wait_ratio"),
        (
            "长帧内等 GPU/呈现占比",
            "base_long_frame_wait_gpu_ratio",
            "long_frame_wait_gpu_ratio",
        ),
        (
            "长帧内 WaitForPresent marker 覆盖",
            "base_long_frame_wait_present_ratio",
            "long_frame_wait_present_ratio",
        ),
        ("长帧门限 ms", "base_long_frame_threshold_ms", "long_frame_threshold_ms"),
        ("长帧数", "base_long_frame_count", "long_frame_count"),
    ],
    "compare_runnable": [
        ("Runnable 占比", "base_runnable_ratio", "runnable_ratio"),
        ("CPU 频率比", "base_cpu_freq_ratio", "cpu_freq_ratio"),
    ],
    "compare_thermal": [
        ("温度峰值 °C", "base_thermal_peak_c", "thermal_peak_c"),
    ],
    "compare_cpu_subsystems": [
        ("物理 ms", "base_physics_ms", "physics_ms"),
        ("动画 ms", "base_anim_ms", "anim_ms"),
        ("UI 重建 ms", "base_ui_rebuild_ms", "ui_rebuild_ms"),
        ("网络 ms", "base_net_ms", "net_ms"),
    ],
    "compare_hitch_sources": [
        ("Shader 编译比", "base_shader_compile_ratio", "shader_compile_ratio"),
        ("IO 等待比", "base_io_wait_ratio", "io_wait_ratio"),
        ("每帧分配 KB", "base_alloc_kb_frame", "alloc_kb_frame"),
    ],
    "compare_memory_pressure": [
        ("内存压力", "base_memory_pressure", "memory_pressure"),
    ],
    "compare_gpu_stats": [
        ("GPU 读带宽(同期)", "base_gpu_read_bw_during", "gpu_read_bw_during"),
        ("GPU Busy(同期)", "base_gpu_busy_avg_during", "gpu_busy_avg_during"),
        ("GPU 最低频率(同期)", "base_gpu_freq_min_during", "gpu_freq_min_during"),
        ("着色核心工作量", "base_gpu_shader_active", "gpu_shader_active"),
        ("着色核心比", "base_gpu_shader_ratio", "gpu_shader_ratio"),
        ("SetPass", "base_setpass", "setpass"),
        ("粒子", "base_particles", "particles"),
        ("Draw Calls", "base_dc", "dc"),
        ("Batches", "base_batches", "batches"),
        ("三角面", "base_tris_avg", "tris"),
    ],
    "compare_gpu_fill": [
        ("着色核心工作量", "base_gpu_shader_active", "gpu_shader_active"),
        ("着色核心比", "base_gpu_shader_ratio", "gpu_shader_ratio"),
        ("Busy×频率 工作量", "base_busy_x_freq", "busy_x_freq"),
        ("Shading 倍率", "", "shader_scale"),
        ("Work 倍率", "", "work_scale"),
    ],
    "present_marker_status": [
        ("WaitForPresent 占帧比", "base_wait_present", "wait_present"),
        ("WaitForCommands 占帧比", "base_wait_commands", "wait_commands"),
        ("长帧内呈现链路", "base_long_frame_wait_present", "long_frame_wait_present"),
        ("呈现覆盖(正常帧)", "base_present_normal", "present_normal"),
    ],
    "compare_present_pipeline": [
        ("GPU completion ms", "base_present_gpu_completion_ms", "present_gpu_completion_ms"),
        ("PendingRelease ms", "base_present_pending_release_ms", "present_pending_release_ms"),
        ("QueuedBuffer ms", "base_present_queued_buffer_ms", "present_queued_buffer_ms"),
        ("匹配帧数", "base_present_pipeline_frames", "present_pipeline_frames"),
        ("管线分类", "", "present_pipeline_class"),
    ],
    "compare_script_gc": [
        ("脚本耗时 ms（超预算帧占比）", "base_perf_script_ms", "perf_script_ms"),
        ("业务 C# 方法占比", "base_perf_script_share", "perf_script_share"),
        ("GC 占比", "base_perf_gc_share", "perf_gc_share"),
        ("符号覆盖", "", "perf_symbol_coverage"),
    ],
    "compare_perf_frames": [
        ("脚本耗时 ms（超预算帧占比）", "base_perf_script_ms", "perf_script_ms"),
        ("业务 C# 方法占比", "base_perf_script_share", "perf_script_share"),
        ("GC 占比", "base_perf_gc_share", "perf_gc_share"),
        ("符号覆盖", "", "perf_symbol_coverage"),
        ("超预算帧样本数", "base_perf_over_budget_samples", "perf_over_budget_samples"),
    ],
    "compare_function_diff": [
        ("函数占比（超预算帧，按身份键）", "base_function_top_share", "function_top_share"),
        ("占比变化", "", "function_top_delta"),
        ("diff 条数", "", "function_diff_count"),
    ],
}


def _fmt(value: float | str) -> str:
    if isinstance(value, float):
        return f"{value:.4g}"
    return str(value)


def _busy_assertable_from_ev(ev: Evidence) -> bool:
    if float(ev.numbers.get("gpu_busy_assertable", 1.0) or 0.0) < 1.0:
        return False
    missing = str(ev.numbers.get("gpu_fill_missing") or "").lower()
    return "utilization" not in missing


def _render_evidence_numbers(evidence: list[Evidence]) -> list[str]:
    """Render metrics by query semantics so report never binds to ev_1/ev_2/..."""
    lines: list[str] = []
    for ev in evidence:
        metrics = _METRIC_FIELDS.get(ev.query)
        if not metrics:
            continue
        for label, base_key, cur_key in metrics:
            if base_key not in ev.numbers and cur_key not in ev.numbers:
                continue
            # 缺 utilization 时 Busy 估算不当主证据，跳过该行。
            if cur_key == "gpu_busy_avg_during" and not _busy_assertable_from_ev(ev):
                lines.append(
                    f"- GPU Busy(同期): 不可判（缺 utilization，估算勿作主证）（`{ev.evidence_id}`）"
                )
                continue
            # 唤醒源缺失时，等 GPU 占比=0 不可当排除。
            if cur_key == "long_frame_wait_gpu_ratio":
                known = float(ev.numbers.get("long_frame_wait_gpu_known", 1.0) or 0.0) >= 1.0
                if not known:
                    lines.append(
                        f"- 长帧内等 GPU/呈现占比: 不可判（阻塞函数/唤醒源缺失）（`{ev.evidence_id}`）"
                    )
                    continue
            parts = []
            if base_key in ev.numbers:
                parts.append(_fmt(ev.numbers[base_key]))
            if cur_key in ev.numbers:
                parts.append(_fmt(ev.numbers[cur_key]))
            lines.append(f"- {label}: {' → '.join(parts)}（`{ev.evidence_id}`）")
    if not lines:
        lines.append("- 本次没有可直接展开的数值证据。")
    return lines


def _render_header(shell: ShellResult) -> list[str]:
    """Shell-level sections shared across all directions (rendered once)."""
    lines: list[str] = ["# 掉帧分析报告（MVP 演示）", ""]
    lines.append("## 外壳笔记")
    for n in shell.notes:
        lines.append(f"- {n}")
    if shell.unusable:
        lines.append("")
        lines.append("## 数据有效性")
        for u in shell.unusable:
            lines.append(f"- {u.device} / {u.session_id}: {u.unusable_reason}")

    if shell.aggregates:
        lines.append("")
        lines.append("## 多局聚合对比（0 token）")
        lines.append(
            "| 段 | 段键 | 版 | 局数 | p95 ms | 超预算 | 长帧数 | 长帧等待 | 其中等GPU | dc | 粒子/SetPass | GPU Busy | GPU 频率 |"
        )
        lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
        for a in shell.aggregates:
            busy_cell = (
                f"{a.gpu_busy_avg_during:.0f}%"
                if getattr(a, "gpu_busy_assertable", True)
                else "不可判"
            )
            gpu_wait_cell = f"{a.long_frame_wait_gpu_ratio:.1%}"
            lines.append(
                f"| {a.scene_segment} | {a.scene_key or '-'} | {a.version} | {a.n} | {a.p95_frame_ms:.2f} | "
                f"{a.over_budget_ratio:.1%} | {a.long_frames_avg:.0f} | "
                f"{a.long_frame_wait_ratio:.1%} | {gpu_wait_cell} | "
                f"{a.dc_avg:.0f} | "
                f"{a.particles:.0f}p/{a.setpass:.0f}sp | {busy_cell} | "
                f"{a.gpu_freq_min_during:.0f} |"
            )

    if shell.function_diffs:
        lines.append("")
        lines.append("## 函数级 diff（跨采集，按函数身份键）")
        lines.append("| 段 | 函数身份键 | 基线占比 | 当前占比 | 变化 | 样本 base/cur | 结论可用 |")
        lines.append("|---|---|---|---|---|---|---|")
        for diff in shell.function_diffs[:10]:
            lines.append(
                f"| {diff.scene_segment} | `{diff.key}` | {diff.baseline_share:.1%} | "
                f"{diff.current_share:.1%} | {diff.delta:+.1%} | "
                f"{diff.baseline_samples}/{diff.current_samples} | "
                f"{'是' if diff.reliable else '样本不足'} |"
            )
    return lines


def _render_direction(
    lines: list[str], suspicious: SuspiciousRange, kernel: KernelResult, *, index: int | None = None
) -> list[str]:
    """Render ONE direction (pair): pairing, internal result, board/evidence.

    State is rebuilt from scratch per direction → this is the "清空窗口再重组" point:
    no per-direction reasoning context leaks into another direction.
    """
    if index is None:
        lines.append(f"## 深挖配对：`{suspicious.pair_id}`")
    else:
        lines.append(f"## 方向 {index}：`{suspicious.pair_id}`（{suspicious.branch.value}）")
    lines.append(f"- 设备: {suspicious.device}")
    lines.append(f"- 场景段: {suspicious.scene_segment}")
    lines.append(f"- 分支: {suspicious.branch.value}")
    lines.append(f"- 分诊: {suspicious.triage_hint}")
    lines.append(f"- 多局一致: {suspicious.consistent_across_sessions}")

    lines.append("")
    lines.append("## 内核结果")
    lines.append(f"- 状态: **{kernel.status}**（轮次 {kernel.rounds}）")
    lines.append(f"- 说明: {kernel.message}")

    if kernel.chain:
        lines.append("")
        lines.append("## 因果链")
        for hop in kernel.chain.hops:
            lines.append(f"- {hop.label} ← `{hop.evidence_id}`")

    lines.append("")
    lines.append("## 关键数字（由证据库填充）")
    lines.extend(_render_evidence_numbers(kernel.evidence))

    # B6：把「3 长帧 + 1 干净帧」逐帧对照表注入报告（供方向间比对与终稿引用）。
    contrast_tables = [
        ev.numbers["frame_contrast_table"]
        for ev in kernel.evidence
        if isinstance(ev.numbers.get("frame_contrast_table"), str) and ev.numbers["frame_contrast_table"].strip()
    ]
    if contrast_tables:
        lines.append("")
        lines.append("## 逐帧对照（B6）")
        lines.extend(contrast_tables)

    lines.append("")
    lines.append("## 事实板（有证据的结论）")
    lines.append("### 已确认")
    for f in kernel.fact_board.confirmed:
        lines.append(f"- {f.text} `{f.evidence_ids}`")
    lines.append("### 已排除")
    for f in kernel.fact_board.excluded:
        lines.append(f"- {f.text} `{f.evidence_ids}`")

    lines.append("")
    lines.append("## 推测板（待验证，不能当事实引用）")
    for f in kernel.fact_board.pending:
        suffix = f"（若成立: {f.expected_if_true}）" if f.expected_if_true else ""
        lines.append(f"- {f.text}{suffix}")

    lines.append("")
    lines.append("## 证据库")
    for e in kernel.evidence:
        lines.append(
            f"- `{e.evidence_id}` hash={e.trace_hash} query=`{e.query}` — {e.summary}"
        )

    lines.append("")
    lines.append(
        "> 每个数字均可回溯到证据 ID；重跑同一 query + trace hash 应得到相同结果。"
        "trace hash 取自 trace 文件内容哈希，改标签不会串证据。"
    )
    return lines


def render_report(
    shell: ShellResult,
    suspicious: SuspiciousRange | None,
    kernel: KernelResult | None,
) -> str:
    """Render report for a single direction (backward-compatible with prior callers)."""
    lines = _render_header(shell)
    if not suspicious or not kernel:
        lines.append("")
        lines.append("无可疑区间进入内核（或已被热门槛拦截）。")
        return "\n".join(lines)
    _render_direction(lines, suspicious, kernel)
    return "\n".join(lines)


def render_multi_report(
    shell: ShellResult,
    directions: list[tuple[SuspiciousRange, KernelResult | None]],
) -> str:
    """Render report for multiple directions.

    Shell header (notes/aggregates/diffs) is rendered once; each direction gets its
    own internal-result section with isolated board/evidence.
    """
    lines = _render_header(shell)
    if not directions:
        lines.append("")
        lines.append("无可疑区间进入内核（或已被热门槛拦截）。")
        return "\n".join(lines)
    for i, (suspicious, kernel) in enumerate(directions, start=1):
        if kernel is not None:
            _render_direction(lines, suspicious, kernel, index=i)
        else:
            lines.append("")
            lines.append(
                f"## 方向 {i}：`{suspicious.pair_id}`（{suspicious.branch.value}）"
            )
            lines.append("- 该方向未进入内核（跳过或被热门槛阻断）。")
    return "\n".join(lines)
