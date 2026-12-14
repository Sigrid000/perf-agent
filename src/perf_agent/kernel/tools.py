from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from perf_agent.ingest.identity import capture_key, trace_content_hash
from perf_agent.ingest.fs_tables import FS_TABLE_NAMES
from perf_agent.ingest.fssession import FsSession
from perf_agent.ingest.paths import TRACE_PROCESSOR
from perf_agent.ingest.trace_processor import TraceProcessorError, query_csv
from perf_agent.frame_contrast import build_frame_contrast
from perf_agent.models import Evidence, SessionMetrics, SuspiciousRange
from perf_agent.shell.compare import find_function_diff

# Agent 只允许查询的固定口径表（A10：fs_* 表层）。
# 以 fs_tables.py 的视图定义为唯一来源，避免两处口径漂移。
FS_TABLES: frozenset[str] = FS_TABLE_NAMES

# Perfetto 标准库中相对稳定、可被 Agent 查询的内建表。
# 其余原始表（如 slice/thread/counter 等易漂移表）不允许直接 JOIN/查询。
STANDARD_LIBRARY: frozenset[str] = frozenset({
    "slice",
    "thread",
    "counter",
    "gpu_counter",
    "perf_sample",
    "sched",
    "chrome",
    "android",
    "metadata",
    "package_list",
    "process",
    "gpu_frequency",
    "cpu_frequency",
    "thermal",
    "power_rail",
})

_ALLOWED_TABLES = FS_TABLES | STANDARD_LIBRARY


def _extract_table_names(sql: str) -> set[str]:
    """从 SELECT 的 FROM/JOIN 子句里提取表名（不带 schema 前缀）。"""
    # 去注释，避免注释里的关键字干扰
    cleaned = re.sub(r"--[^\n]*", " ", sql)
    cleaned = re.sub(r"/\*.*?\*/", " ", cleaned, flags=re.DOTALL)
    tables: set[str] = set()
    for m in re.finditer(
        r"\b(?:FROM|INNER\s+JOIN|LEFT\s+JOIN|RIGHT\s+JOIN|CROSS\s+JOIN|NATURAL\s+JOIN|JOIN)\s+"
        r"([a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)?)",
        cleaned,
        re.IGNORECASE,
    ):
        name = m.group(1).lower()
        # 剥离可能的 schema 前缀：main.fs_frame_window -> fs_frame_window
        if "." in name:
            name = name.split(".")[-1]
        # 跳过子查询/CTE 占位（"(" 已被正则排除，这里只挡字面量关键字）
        if name in {"select", "dual"}:
            continue
        tables.add(name)
    return tables


class ReadOnlyToolkit:
    """
    Intent-scoped tools over fixture sessions (stand-in for fs_* SQL).
    Every call auto-logs Evidence.
    """

    def __init__(
        self,
        sessions: list[SessionMetrics],
        suspicious: SuspiciousRange,
        traces: dict[str, Path] | None = None,
    ):
        self._by_id = {s.session_id: s for s in sessions if s.device == suspicious.device}
        self.suspicious = suspicious
        self.traces = traces or {}
        self.evidence: list[Evidence] = []
        self._n = 0
        self._hash_cache: dict[str, str] = {}

    def _trace_hash(self, session_id: str) -> str:
        """证据哈希认「这份 trace 文件的内容」，不认设备/局号这类可被改写的标签。"""
        cached = self._hash_cache.get(session_id)
        if cached:
            return cached
        session = self._by_id.get(session_id)
        digest = session.trace_content_hash if session is not None else ""
        if not digest:
            path = self.traces.get(session_id)
            if path is not None and Path(path).exists():
                try:
                    digest = trace_content_hash(Path(path))
                except OSError:
                    digest = ""
        if not digest:
            # 拿不到文件内容时明确降级成标签哈希（label: 前缀），别冒充内容哈希。
            label = "label:" + capture_key(
                self.suspicious.device, session_id, self.suspicious.scene_segment
            )
            digest = hashlib.sha1(label.encode()).hexdigest()[:12]
        self._hash_cache[session_id] = digest
        return digest

    def _log(self, query: str, session_id: str, summary: str, numbers: dict[str, Any]) -> Evidence:
        self._n += 1
        ev = Evidence(
            evidence_id=f"ev_{self._n}",
            query=query,
            trace_hash=self._trace_hash(session_id),
            summary=summary,
            numbers={k: (round(v, 4) if isinstance(v, float) else v) for k, v in numbers.items()},
        )
        self.evidence.append(ev)
        return ev

    def _pair(self) -> tuple[SessionMetrics, SessionMetrics]:
        return (
            self._by_id[self.suspicious.baseline_session],
            self._by_id[self.suspicious.current_session],
        )

    def compare_wait_present(self) -> Evidence:
        b, c = self._pair()
        return self._log(
            "compare_wait_present",
            c.session_id,
            f"WaitForPresent 占帧比 base={b.wait_present_ratio:.2f} cur={c.wait_present_ratio:.2f}",
            {
                "base_wait_present_ratio": b.wait_present_ratio,
                "wait_present_ratio": c.wait_present_ratio,
            },
        )

    def compare_wait_commands(self) -> Evidence:
        b, c = self._pair()
        return self._log(
            "compare_wait_commands",
            c.session_id,
            f"WaitForCommands 占帧比 base={b.wait_commands_ratio:.2f} cur={c.wait_commands_ratio:.2f}",
            {
                "base_wait_commands_ratio": b.wait_commands_ratio,
                "wait_commands_ratio": c.wait_commands_ratio,
            },
        )

    def compare_long_frame_wait(self) -> Evidence:
        """长帧（参考文档 A11：frame_ms > budget_ms）里主线程等待占比。

        区分「等 GPU/呈现」（waker 指向 Gfx/RenderThread/SurfaceFlinger）与
        「被锁/被抢占」，在没有 Gfx.WaitForPresent marker 的 release 包里也能判。
        """
        b, c = self._pair()
        gpu_known = bool(b.long_frame_wait_gpu_known and c.long_frame_wait_gpu_known)
        gpu_part = (
            f"其中等 GPU/呈现 {b.long_frame_wait_gpu_ratio:.2f}→{c.long_frame_wait_gpu_ratio:.2f}"
            if gpu_known
            else "等 GPU/呈现唤醒=不可判（阻塞函数/唤醒源缺失）"
        )
        return self._log(
            "compare_long_frame_wait",
            c.session_id,
            (
                f"长帧({b.long_frame_count}→{c.long_frame_count} 帧, 门限 "
                f"{b.long_frame_threshold_ms:.1f}→{c.long_frame_threshold_ms:.1f}ms) 主线程等待 "
                f"{b.long_frame_wait_ratio:.2f}→{c.long_frame_wait_ratio:.2f}; "
                f"{gpu_part}; "
                f"呈现链路覆盖 {b.long_frame_wait_present_ratio:.2f}"
                f"→{c.long_frame_wait_present_ratio:.2f}"
            ),
            {
                "base_long_frame_wait_ratio": b.long_frame_wait_ratio,
                "long_frame_wait_ratio": c.long_frame_wait_ratio,
                "base_long_frame_wait_gpu_ratio": b.long_frame_wait_gpu_ratio,
                "long_frame_wait_gpu_ratio": c.long_frame_wait_gpu_ratio,
                "long_frame_wait_gpu_known": 1.0 if gpu_known else 0.0,
                "base_long_frame_wait_present_ratio": b.long_frame_wait_present_ratio,
                "long_frame_wait_present_ratio": c.long_frame_wait_present_ratio,
                "base_long_frame_count": float(b.long_frame_count),
                "long_frame_count": float(c.long_frame_count),
                "base_long_frame_threshold_ms": b.long_frame_threshold_ms,
                "long_frame_threshold_ms": c.long_frame_threshold_ms,
            },
        )

    def compare_loading_overlap(self) -> Evidence:
        b, c = self._pair()
        return self._log(
            "compare_loading_overlap",
            c.session_id,
            f"loading_overlap base={b.loading_overlap_ratio:.2f} cur={c.loading_overlap_ratio:.2f}",
            {
                "base_loading_overlap_ratio": b.loading_overlap_ratio,
                "loading_overlap_ratio": c.loading_overlap_ratio,
            },
        )

    def compare_runnable(self) -> Evidence:
        b, c = self._pair()
        return self._log(
            "compare_runnable",
            c.session_id,
            f"runnable_ratio base={b.runnable_ratio:.2f} cur={c.runnable_ratio:.2f}; "
            f"cpu_freq {b.cpu_freq_ratio:.2f}→{c.cpu_freq_ratio:.2f}",
            {
                "base_runnable_ratio": b.runnable_ratio,
                "runnable_ratio": c.runnable_ratio,
                "base_cpu_freq_ratio": b.cpu_freq_ratio,
                "cpu_freq_ratio": c.cpu_freq_ratio,
                "thermal_throttled": 1.0 if c.thermal_throttled else 0.0,
            },
        )

    def compare_thermal(self) -> Evidence:
        b, c = self._pair()
        return self._log(
            "compare_thermal",
            c.session_id,
            (
                f"窗口峰值温度 base={b.thermal_peak_c:.1f}°C cur={c.thermal_peak_c:.1f}°C; "
                f"Thermal Status base={b.thermal_status or 'n/a'} cur={c.thermal_status or 'n/a'}; "
                f"thermal_throttled={c.thermal_throttled}"
            ),
            {
                "base_thermal_peak_c": b.thermal_peak_c,
                "thermal_peak_c": c.thermal_peak_c,
                "base_thermal_throttled": 1.0 if b.thermal_throttled else 0.0,
                "thermal_throttled": 1.0 if c.thermal_throttled else 0.0,
            },
        )

    def compare_cpu_subsystems(self) -> Evidence:
        b, c = self._pair()
        return self._log(
            "compare_cpu_subsystems",
            c.session_id,
            (
                f"physics {b.physics_ms:.2f}→{c.physics_ms:.2f}; "
                f"anim {b.anim_ms:.2f}→{c.anim_ms:.2f}; "
                f"ui {b.ui_rebuild_ms:.2f}→{c.ui_rebuild_ms:.2f}; "
                f"net {b.net_ms:.2f}→{c.net_ms:.2f}"
            ),
            {
                "base_physics_ms": b.physics_ms,
                "physics_ms": c.physics_ms,
                "base_anim_ms": b.anim_ms,
                "anim_ms": c.anim_ms,
                "base_ui_rebuild_ms": b.ui_rebuild_ms,
                "ui_rebuild_ms": c.ui_rebuild_ms,
                "base_net_ms": b.net_ms,
                "net_ms": c.net_ms,
            },
        )

    def compare_hitch_sources(self) -> Evidence:
        b, c = self._pair()
        return self._log(
            "compare_hitch_sources",
            c.session_id,
            (
                f"shader_compile {b.shader_compile_ratio:.2f}→{c.shader_compile_ratio:.2f}; "
                f"io_wait {b.io_wait_ratio:.2f}→{c.io_wait_ratio:.2f}; "
                f"alloc_kb {b.alloc_kb_frame:.1f}→{c.alloc_kb_frame:.1f}"
            ),
            {
                "base_shader_compile_ratio": b.shader_compile_ratio,
                "shader_compile_ratio": c.shader_compile_ratio,
                "base_io_wait_ratio": b.io_wait_ratio,
                "io_wait_ratio": c.io_wait_ratio,
                "base_alloc_kb_frame": b.alloc_kb_frame,
                "alloc_kb_frame": c.alloc_kb_frame,
            },
        )

    def compare_memory_pressure(self) -> Evidence:
        b, c = self._pair()
        return self._log(
            "compare_memory_pressure",
            c.session_id,
            f"memory_pressure {b.memory_pressure:.2f}→{c.memory_pressure:.2f}",
            {
                "base_memory_pressure": b.memory_pressure,
                "memory_pressure": c.memory_pressure,
            },
        )

    def compare_gpu_stats(self) -> Evidence:
        b, c = self._pair()
        missing = str(c.gpu_fill_missing or b.gpu_fill_missing or "")
        busy_ok = "utilization" not in {
            m.strip().lower() for m in missing.split(",") if m.strip()
        }
        busy_part = (
            f"busy_during {b.gpu_busy_avg_during:.1f}→{c.gpu_busy_avg_during:.1f}; "
            if busy_ok
            else "busy=不可判(缺 utilization，估算勿作主证); "
        )
        return self._log(
            "compare_gpu_stats",
            c.session_id,
            f"GPU bw_during {b.gpu_read_bw_during:.1f}→{c.gpu_read_bw_during:.1f}; "
            f"{busy_part}"
            f"shader_core {b.gpu_shader_active:.0f}→{c.gpu_shader_active:.0f}"
            f"(ratio {b.gpu_shader_ratio:.1f}→{c.gpu_shader_ratio:.1f}，翻高≈过度绘制/着色变重); "
            f"setpass {b.setpass:.0f}→{c.setpass:.0f}; particles {b.particles:.0f}→{c.particles:.0f}"
            + (f"; 缺计数器={c.gpu_fill_missing}(相关维度不可判)" if c.gpu_fill_missing else ""),
            {
                "base_gpu_read_bw_during": b.gpu_read_bw_during,
                "gpu_read_bw_during": c.gpu_read_bw_during,
                "base_gpu_busy_avg_during": b.gpu_busy_avg_during,
                "gpu_busy_avg_during": c.gpu_busy_avg_during,
                "gpu_busy_assertable": 1.0 if busy_ok else 0.0,
                "base_gpu_shader_active": b.gpu_shader_active,
                "gpu_shader_active": c.gpu_shader_active,
                "base_gpu_shader_ratio": b.gpu_shader_ratio,
                "gpu_shader_ratio": c.gpu_shader_ratio,
                "gpu_fill_missing": c.gpu_fill_missing,
                "base_gpu_freq_min_during": b.gpu_freq_min_during,
                "gpu_freq_min_during": c.gpu_freq_min_during,
                "base_setpass": b.setpass,
                "setpass": c.setpass,
                "base_particles": b.particles,
                "particles": c.particles,
                "base_dc": b.fs_dc_avg,
                "dc": c.fs_dc_avg,
                "base_batches": b.fs_batches_avg,
                "batches": c.fs_batches_avg,
                "base_tris": b.fs_tris_avg,
                "tris": c.fs_tris_avg,
                "base_long_frame_wait_present_normal_ratio": b.long_frame_present_normal_ratio,
                "long_frame_wait_present_normal_ratio": c.long_frame_present_normal_ratio,
                "base_frame_budget_ms": b.frame_budget_ms,
                "frame_budget_ms": c.frame_budget_ms,
            },
        )

    def compare_gpu_fill(self) -> Evidence:
        """GPU 填充/着色负载的标量化对比：给出『×倍』与『缺哪些计数器』，便于收敛。"""
        b, c = self._pair()
        scale = (c.gpu_shader_active / b.gpu_shader_active) if b.gpu_shader_active > 0 else 0.0
        b_work = b.gpu_busy_avg_during * b.gpu_freq_min_during
        c_work = c.gpu_busy_avg_during * c.gpu_freq_min_during
        work_scale = (c_work / b_work) if b_work > 0 else 0.0
        missing = c.gpu_fill_missing or "none"
        return self._log(
            "compare_gpu_fill",
            c.session_id,
            (
                f"填充/着色负载 shader_core ×{scale:.2f}、busy×freq ×{work_scale:.2f}；"
                f"shader_ratio {b.gpu_shader_ratio:.2f}→{c.gpu_shader_ratio:.2f}；"
                f"缺计数器={missing}"
            ),
            {
                "base_gpu_shader_active": b.gpu_shader_active,
                "gpu_shader_active": c.gpu_shader_active,
                "shader_scale": scale,
                "base_busy_x_freq": b_work,
                "busy_x_freq": c_work,
                "work_scale": work_scale,
                "base_gpu_shader_ratio": b.gpu_shader_ratio,
                "gpu_shader_ratio": c.gpu_shader_ratio,
                "base_gpu_busy_avg_during": b.gpu_busy_avg_during,
                "gpu_busy_avg_during": c.gpu_busy_avg_during,
            },
        )

    def compare_present_pipeline(self) -> Evidence:
        """Present 管线三阶段延迟：GPU completion / PendingRelease / QueuedBuffer。"""
        b, c = self._pair()
        if not c.present_pipeline_measured and not b.present_pipeline_measured:
            return self._log(
                "compare_present_pipeline",
                c.session_id,
                "Present 管线 counter 未测量（缺 GPU completion/PendingRelease/QueuedBuffer）",
                {
                    "present_pipeline_measured": 0.0,
                    "present_pipeline_class": "unavailable",
                },
            )
        return self._log(
            "compare_present_pipeline",
            c.session_id,
            (
                f"Present 管线 class {b.present_pipeline_class or 'n/a'}→"
                f"{c.present_pipeline_class or 'n/a'}；"
                f"GPU completion {b.present_gpu_completion_ms:.2f}→"
                f"{c.present_gpu_completion_ms:.2f}ms；"
                f"PendingRelease {b.present_pending_release_ms:.2f}→"
                f"{c.present_pending_release_ms:.2f}ms；"
                f"QueuedBuffer {b.present_queued_buffer_ms:.2f}→"
                f"{c.present_queued_buffer_ms:.2f}ms"
                f"（匹配帧 {b.present_pipeline_frames}→{c.present_pipeline_frames}）"
            ),
            {
                "present_pipeline_measured": 1.0 if c.present_pipeline_measured else 0.0,
                "base_present_gpu_completion_ms": b.present_gpu_completion_ms,
                "present_gpu_completion_ms": c.present_gpu_completion_ms,
                "base_present_pending_release_ms": b.present_pending_release_ms,
                "present_pending_release_ms": c.present_pending_release_ms,
                "base_present_queued_buffer_ms": b.present_queued_buffer_ms,
                "present_queued_buffer_ms": c.present_queued_buffer_ms,
                "base_present_pipeline_frames": float(b.present_pipeline_frames),
                "present_pipeline_frames": float(c.present_pipeline_frames),
                "present_pipeline_class": c.present_pipeline_class or "unavailable",
            },
        )

    def present_marker_status(self) -> Evidence:
        """呈现/命令 marker 可测性：哪些 marker 有数据、哪些为 0（不可判）。"""
        b, c = self._pair()

        def flags(ms) -> dict[str, float]:
            return {
                "wait_present": ms.wait_present_ratio,
                "wait_commands": ms.wait_commands_ratio,
                "long_frame_wait_present": ms.long_frame_wait_present_ratio,
                "present_normal": ms.long_frame_present_normal_ratio,
                "long_frame_wait": ms.long_frame_wait_ratio,
            }

        fb, fc = flags(b), flags(c)
        measurable = [k for k, v in fc.items() if v > 0.0]
        missing = [k for k, v in fc.items() if v <= 0.0]
        return self._log(
            "present_marker_status",
            c.session_id,
            (
                f"可测 marker={measurable or 'none'}；缺失/为0={missing or 'none'}；"
                f"wait_present {fb['wait_present']:.2f}→{fc['wait_present']:.2f}，"
                f"present 覆盖 {fb['present_normal']:.2f}→{fc['present_normal']:.2f}"
            ),
            {
                **{f"base_{k}": v for k, v in fb.items()},
                **{k: v for k, v in fc.items()},
            },
        )

    def compare_perf_frames(self) -> Evidence:
        """逐帧调用栈归因对比（参考文档 A6/A9/A11）。

        文档口径：把 simpleperf 样本按 `[frame_start, frame_end)` 落到每一帧，
        再还原到 C# 方法；这里对比「超预算帧」里的业务方法与 GC 占比，以及
        逐帧热点差分（超预算帧 vs 正常帧）。没有逐帧归因时明确「未测量」。
        """
        b, c = self._pair()
        measured = c.perf_measured
        if not measured:
            text = (
                "本批没有逐帧 perf 归因（无 perf.data / 符号 / 时钟不可换算），"
                "不能据此排除脚本或 GC"
            )
        else:
            coverage = f"符号覆盖 {c.perf_symbol_coverage:.0%}（<50% 时 GC 不可判）"
            top = c.perf_top_diff[0]["name"] if c.perf_top_diff else "无"
            # B6：正常/干净帧的帧内 Top，作为「超预算帧 vs 正常帧」的对照基线。
            clean = (
                "、".join(
                    f"{x.get('name', '?')}({float(x.get('share', 0)):.0%})"
                    for x in c.perf_top_normal[:3]
                )
                or "无"
            )
            text = (
                f"超预算帧样本 {c.perf_over_budget_samples} 个（共 {c.perf_frame_count} 帧有样本）；"
                f"业务 C# 方法占比 {b.perf_script_share:.1%}→{c.perf_script_share:.1%}；"
                f"GC 占比 {b.perf_gc_share:.1%}→{c.perf_gc_share:.1%}；"
                f"超预算相对正常帧抬升最大的函数={top}；干净帧(正常)Top={clean}；{coverage}"
            )
        numbers: dict[str, Any] = {
            "base_perf_measured": 1.0 if b.perf_measured else 0.0,
            "perf_measured": 1.0 if measured else 0.0,
            "base_perf_over_budget_samples": float(b.perf_over_budget_samples),
            "perf_over_budget_samples": float(c.perf_over_budget_samples),
            "base_perf_script_share": b.perf_script_share,
            "perf_script_share": c.perf_script_share,
            "base_perf_script_ms": b.perf_script_ms,
            "perf_script_ms": c.perf_script_ms,
            "base_perf_gc_share": b.perf_gc_share,
            "perf_gc_share": c.perf_gc_share,
            "perf_symbol_coverage": c.perf_symbol_coverage,
            "perf_top_normal": json.dumps(c.perf_top_normal[:8], ensure_ascii=False),
            "perf_top_diff": json.dumps(c.perf_top_diff, ensure_ascii=False),
        }
        # B6：把「3 长帧 + 1 干净帧」逐帧对照表附在证据上，供上下文与报告注入。
        contrast = build_frame_contrast(c.perf_frames)
        if contrast is not None:
            numbers["frame_contrast"] = json.dumps(contrast["frames"], ensure_ascii=False)
            numbers["frame_contrast_table"] = contrast["table"]
            numbers["frame_contrast_count"] = float(len(contrast["frames"]))
        return self._log("compare_perf_frames", c.session_id, text, numbers)

    def compare_function_diff(self, limit: int = 5) -> Evidence:
        """跨采集函数级 diff（A8）：同一段内两版「超预算帧」的函数占比差。

        比的是函数身份键（业务 `Assembly::C# 签名`、引擎 `模块!符号`），
        所以能回答「这版是哪个函数变重了」而不是「这帧地址变了」。
        """
        b, c = self._pair()
        if not (b.usable and c.usable):
            return self._log(
                "compare_function_diff",
                c.session_id,
                "两局不都可用，函数级 diff 不做（可用性由外壳判定）",
                {"function_diff_count": 0.0, "function_top_reliable": 0.0},
            )
        diffs = find_function_diff([b, c])
        rows = diffs[: max(1, limit)]
        if not rows:
            text = "无函数级 diff：本批没有逐帧归因，或差量低于门限"
        else:
            text = "；".join(
                f"{row.key} {row.baseline_share:.1%}→{row.current_share:.1%}"
                + ("" if row.reliable else "(样本不足，仅表示出现过)")
                for row in rows
            )
        return self._log(
            "compare_function_diff",
            c.session_id,
            text,
            {
                "function_diff_count": float(len(diffs)),
                "base_function_top_share": rows[0].baseline_share if rows else 0.0,
                "function_top_share": rows[0].current_share if rows else 0.0,
                "function_top_delta": rows[0].delta if rows else 0.0,
                "function_top_reliable": 1.0 if rows and rows[0].reliable else 0.0,
                "function_diff": json.dumps(
                    [
                        {
                            "key": row.key,
                            "name": row.name,
                            "base_share": round(row.baseline_share, 4),
                            "cur_share": round(row.current_share, 4),
                            "delta": round(row.delta, 4),
                            "reliable": row.reliable,
                        }
                        for row in rows
                    ],
                    ensure_ascii=False,
                ),
            },
        )

    def frame_samples(self, limit: int = 3) -> Evidence:
        """参考文档 B6：锁定卡顿段后，给出最多 N 个长帧 + 1 个正常对照帧的帧内 Top 函数。"""
        cur = self._by_id[self.suspicious.current_session]
        frames = list(cur.perf_frames or [])
        overs = [f for f in frames if f.get("over_budget")]
        overs.sort(key=lambda f: -float(f.get("dur_ms", 0.0)))
        picked = overs[: max(1, limit)]
        normals = [f for f in frames if not f.get("over_budget")]
        normals.sort(key=lambda f: -int(f.get("samples", 0)))
        if normals:
            picked.append(normals[0])
        summary = (
            f"{len(picked)} 帧（超预算 {len(picked) - (1 if normals else 0)} + "
            f"正常对照 {1 if normals else 0}）；"
            + "; ".join(
                f"帧{f.get('frame_seq')} {float(f.get('dur_ms', 0.0)):.1f}ms/"
                f"{int(f.get('samples', 0))}样本"
                + (
                    f"(只报出现过)"
                    if not f.get("ms_reported", True)
                    else ""
                )
                for f in picked
            )
            if picked
            else "本批没有逐帧 perf 归因"
        )
        return self._log(
            "frame_samples",
            cur.session_id,
            summary,
            {
                "frame_count": float(len(picked)),
                "perf_measured": 1.0 if cur.perf_measured else 0.0,
                "frames": json.dumps(picked, ensure_ascii=False),
            },
        )

    def frame_contrast(self, long_n: int = 3) -> Evidence:
        """参考文档 B6：3 个长帧 + 1 个干净帧的逐帧对照表（函数占比矩阵）。

        表结构与 compare_perf_frames 附带的 frame_contrast_table 一致；
        这里单独暴露成工具，供 LLM 规划器在需要时显式取用。
        """
        cur = self._by_id[self.suspicious.current_session]
        contrast = build_frame_contrast(cur.perf_frames, long_n=long_n)
        if contrast is None:
            return self._log(
                "frame_contrast",
                cur.session_id,
                "本批没有可用的逐帧 perf 归因，无法做 B6 逐帧对照",
                {
                    "frame_contrast_count": 0.0,
                    "perf_measured": 1.0 if cur.perf_measured else 0.0,
                },
            )
        seqs = ",".join(str(f.get("frame_seq")) for f in contrast["frames"])
        n_clean = 1 if contrast["clean"] else 0
        summary = (
            f"B6 逐帧对照：{len(contrast['longs'])} 长帧 + {n_clean} 干净帧（帧 {seqs}）"
        )
        return self._log(
            "frame_contrast",
            cur.session_id,
            summary,
            {
                "frame_contrast_count": float(len(contrast["frames"])),
                "perf_measured": 1.0 if cur.perf_measured else 0.0,
                "frame_contrast": json.dumps(contrast["frames"], ensure_ascii=False),
                "frame_contrast_table": contrast["table"],
            },
        )

    def compare_top_functions(self, limit: int = 0) -> Evidence:
        b, c = self._pair()
        return self._log(
            "compare_top_functions",
            c.session_id,
            "top functions compared",
            {
                "base_top": json.dumps(b.top_functions[:limit] if limit > 0 else b.top_functions, ensure_ascii=False),
                "cur_top": json.dumps(c.top_functions[:limit] if limit > 0 else c.top_functions, ensure_ascii=False),
            },
        )

    def spot_check_other_sessions(self) -> Evidence:
        """Cheap verification: same-intent metric direction on other current sessions.

        没有其他可用局时跳过（``spot_skipped=1``、``spot_consistent=1``），不挡结论；
        有其他局时才要求同向信号一致。
        """
        seg = self.suspicious.scene_segment
        others = [
            s
            for s in self._by_id.values()
            if s.version == "current"
            and s.scene_segment == seg
            and s.session_id != self.suspicious.current_session
            and s.usable
        ]
        if not others:
            return self._log(
                "spot_check_other_sessions",
                self.suspicious.current_session,
                "无其他可用局，定点验证跳过",
                {"spot_consistent": 1.0, "spot_skipped": 1.0},
            )

        branch = self.suspicious.branch.value
        if branch == "cpu":
            ratios = {s.session_id: s.wait_commands_ratio for s in others}
            ok = all(r >= 0.25 for r in ratios.values())
            metric = "WaitForCommands"
        elif branch == "loading":
            ratios = {s.session_id: s.loading_overlap_ratio for s in others}
            ok = all(r >= 0.20 for r in ratios.values())
            metric = "loading_overlap"
        elif branch == "scheduler":
            ratios = {s.session_id: s.runnable_ratio for s in others}
            ok = all(r >= 0.30 for r in ratios.values())
            metric = "runnable"
        else:
            present = {s.session_id: s.wait_present_ratio for s in others}
            if any(r > 0 for r in present.values()):
                ratios = present
                ok = all(r >= 0.35 for r in ratios.values())
                metric = "WaitForPresent"
            else:
                # release 包没有 WaitForPresent marker：用长帧主线程等待占比做同向验证。
                ratios = {s.session_id: s.long_frame_wait_ratio for s in others}
                ok = all(r >= 0.45 for r in ratios.values())
                metric = "长帧主线程等待占比"

        return self._log(
            "spot_check_other_sessions",
            self.suspicious.current_session,
            f"其他局 {metric} 一致性={ok}; {ratios}",
            {
                "spot_consistent": 1.0 if ok else 0.0,
                "spot_skipped": 0.0,
                **{f"m_{k}": v for k, v in ratios.items()},
            },
        )

    def list_signals(self) -> Evidence:
        """外壳可用信号清单（供规划/模型决策，不碰 trace 文件）。"""
        cur = self._by_id.get(self.suspicious.current_session)
        notes = (cur.notes or []) if cur else []
        signals = {
            "fs_frame_available": bool(cur and cur.frame_source),
            "streamline_available": any("Streamline" in n for n in notes),
            "simpleperf_available": any("simpleperf" in n for n in notes),
            "per_frame_perf_available": bool(cur and cur.perf_measured),
            "per_frame_frames": float(len(cur.perf_frames)) if cur else 0.0,
            "present_pipeline_available": bool(cur and cur.long_frame_wait_present_ratio > 0),
            "present_pipeline_delay_available": bool(cur and cur.present_pipeline_measured),
            "long_frame_wait_available": bool(cur and cur.long_frame_count > 0),
            "gpu_stats_available": bool(
                cur and (cur.gpu_read_bw_during > 0 or cur.fs_dc_avg > 0)
            ),
        }
        return self._log(
            "list_signals",
            self.suspicious.current_session,
            f"可用信号: {signals}",
            {f"sig_{k}": 1.0 if v else 0.0 for k, v in signals.items()},
        )

    def query(self, sql: str) -> Evidence:
        """只读 SQL 直查 trace（P0 快捷通道）。

        约束：只允许单条 SELECT；禁止 DDL/DML/ATTACH/PRAGMA；无 LIMIT 时自动补 LIMIT 200。
        只允许查询 fs_* 固定口径表 + 标准库表，禁止直接 JOIN Perfetto 原始表（A10）。
        只有 `traces` 里提供了当前局 trace 路径时才可用。
        """
        trace = self.traces.get(self.suspicious.current_session)
        sid = self.suspicious.current_session
        if not trace:
            return self._log("query", sid, "未提供 trace 路径，query 不可用", {"query_ok": 0.0})
        stripped = sql.strip().rstrip(";")
        if not re.match(r"(?is)^select\b", stripped):
            return self._log("query", sid, f"拒绝非 SELECT：{stripped[:80]}", {"query_ok": 0.0})
        low = stripped.lower()
        banned = ("attach", "drop ", "delete", "update ", "insert ", "create ", "pragma")
        if any(tok in low for tok in banned):
            return self._log("query", sid, f"拒绝危险语句：{stripped[:80]}", {"query_ok": 0.0})
        # A10：白名单校验——只允许 fs_* 表 + 标准库，禁止直接查原始 Perfetto 表。
        referenced = _extract_table_names(stripped)
        bad = referenced - _ALLOWED_TABLES
        if bad:
            return self._log(
                "query",
                sid,
                f"拒绝非允许表：{sorted(bad)}（仅允许 fs_* 表 + 标准库）",
                {"query_ok": 0.0, "rejected_tables": sorted(bad)},
            )
        if " limit " not in low:
            stripped = f"{stripped} LIMIT 200"
        # A10：每份归档加载一次 Trace Processor session（含 fs_* 视图），之后查询多次。
        # warm session 不可用（缺 trace_processor 可执行文件等）时退化为一次性查询。
        try:
            session = FsSession.get(TRACE_PROCESSOR, trace)
            rows = session.query(stripped)
        except TraceProcessorError:
            try:
                rows = query_csv(trace, stripped, tp=TRACE_PROCESSOR)
            except TraceProcessorError as exc:
                return self._log(
                    "query", sid, f"查询失败：{str(exc)[:200]}", {"query_ok": 0.0}
                )
        sample = rows[0] if rows else "空"
        return self._log(
            "query",
            sid,
            f"{len(rows)} 行；首行={sample}",
            {"query_ok": 1.0, "query_rows": float(len(rows))},
        )

    def dispatch(self, name: str, args: dict | None = None) -> Evidence:
        args = args or {}
        table = {
            "compare_wait_present": self.compare_wait_present,
            "compare_wait_commands": self.compare_wait_commands,
            "compare_loading_overlap": self.compare_loading_overlap,
            "compare_long_frame_wait": self.compare_long_frame_wait,
            "compare_runnable": self.compare_runnable,
            "compare_thermal": self.compare_thermal,
            "compare_cpu_subsystems": self.compare_cpu_subsystems,
            "compare_hitch_sources": self.compare_hitch_sources,
            "compare_memory_pressure": self.compare_memory_pressure,
            "compare_gpu_stats": self.compare_gpu_stats,
            "compare_gpu_fill": self.compare_gpu_fill,
            "present_marker_status": self.present_marker_status,
            "compare_present_pipeline": self.compare_present_pipeline,
            "compare_perf_frames": self.compare_perf_frames,
            "compare_function_diff": self.compare_function_diff,
            "frame_samples": self.frame_samples,
            "frame_contrast": self.frame_contrast,
            "compare_script_gc": self.compare_perf_frames,  # 兼容旧名，语义已改为逐帧归因
            "compare_top_functions": self.compare_top_functions,
            "spot_check_other_sessions": self.spot_check_other_sessions,
            "list_signals": self.list_signals,
            "query": self.query,
        }
        if name not in table:
            raise KeyError(f"unknown tool: {name}")
        if name == "query":
            return self.query(str(args.get("sql") or ""))
        if name == "compare_top_functions":
            try:
                limit = int(args.get("limit") or 0)
            except (TypeError, ValueError):
                limit = 0
            return self.compare_top_functions(limit=limit)
        return table[name]()
