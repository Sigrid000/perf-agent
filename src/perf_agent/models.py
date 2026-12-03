from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Branch(str, Enum):
    GPU = "gpu"
    CPU = "cpu"
    LOADING = "loading"
    SCHEDULER = "scheduler"


@dataclass
class SessionMetrics:
    """One play session, already reduced to fixed-口径 aggregates."""

    device: str
    version: str  # "baseline" | "current"
    session_id: str  # baseline1 / session2 ...
    scene_segment: str
    usable: bool = True
    unusable_reason: str | None = None
    mean_frame_ms: float = 0.0
    p95_frame_ms: float = 0.0
    over_budget_ratio: float = 0.0
    wait_present_ratio: float = 0.0
    # Render-thread Gfx.WaitForCommands share (waiting on main thread).
    wait_commands_ratio: float = 0.0
    # Fraction of over-budget frames overlapping scene/asset loading.
    loading_overlap_ratio: float = 0.0
    # Share of time key threads sit Runnable (queued) without Running.
    runnable_ratio: float = 0.0
    # 长帧（参考文档 A11：超预算帧 = frame_ms > budget_ms）里主线程在等什么。
    # 文档没有「中位数动态门限」这类口径；阈值就是项目帧预算。
    long_frame_count: int = 0
    long_frame_threshold_ms: float = 0.0  # == frame_budget_ms（保留字段名便于报告引用）
    long_frame_wait_ratio: float = 0.0
    long_frame_wait_present_ratio: float = 0.0
    # 长帧等待里由「GPU/呈现侧唤醒」解释的占比（不依赖 Gfx.WaitForPresent marker）。
    long_frame_wait_gpu_ratio: float = 0.0
    # False：阻塞函数/唤醒源全空或 NULL，wait_gpu_ratio=0 表示不可判，不能当「已排除等 GPU」。
    long_frame_wait_gpu_known: bool = True
    long_frame_present_normal_ratio: float = 0.0  # 正常帧里呈现链路占比（对照）
    frame_budget_ms: float = 0.0
    frame_count: int = 0
    # ---- simpleperf：按帧归属的调用栈归因（参考文档 A6/A9/A11） ----
    # 文档要求「帧 → 样本 → 函数 → C# 方法」，而不是把所有长帧合成一个占比。
    perf_measured: bool = False  # 是否真的把样本落到帧上（否则 perf_* 恒 0，不可断言）
    perf_source: str = ""  # trace_processor:cpu_profile_stack_sample | simpleperf script ...
    perf_sample_total: int = 0
    perf_sample_assigned: int = 0  # 成功落到某一帧的样本数
    perf_frame_count: int = 0  # 有样本的帧数
    perf_over_budget_samples: int = 0
    perf_script_share: float = 0.0  # 超预算帧内归到「业务 C# 方法」的样本占比
    perf_gc_share: float = 0.0  # 超预算帧内命中 GC 相关函数的样本占比
    perf_symbol_coverage: float = 0.0  # 超预算帧内栈顶能还原成函数名的占比（低则不可判）
    perf_script_ms: float = 0.0  # perf_script_share × 超预算帧总时长（≥20 样本才给）
    perf_top_over_budget: list[dict[str, Any]] = field(default_factory=list)
    perf_top_normal: list[dict[str, Any]] = field(default_factory=list)
    perf_top_diff: list[dict[str, Any]] = field(default_factory=list)
    perf_frames: list[dict[str, Any]] = field(default_factory=list)  # 逐帧 top 函数（A11/B6）
    # 参考文档 A5：样本落在主线程 Running 区间的命中率，应 ≥ 0.99 才算对齐成立。
    clock_hit_rate: float | None = None

    # Extra reductions for broader routing (all optional; default 0 = unused).
    physics_ms: float = 0.0
    anim_ms: float = 0.0
    ui_rebuild_ms: float = 0.0
    net_ms: float = 0.0
    alloc_kb_frame: float = 0.0
    shader_compile_ratio: float = 0.0
    io_wait_ratio: float = 0.0
    memory_pressure: float = 0.0  # 0..1
    cpu_freq_ratio: float = 1.0  # vs max; <0.85 suggests throttle
    present_idle_ratio: float = 0.0  # WaitForTargetFPS / pacing wait (GPU not busy)
    # Present 管线延迟（[F] GPU completion / PendingRelease / QueuedBuffer）。
    # measured=False 时下列数值不可断言；classification=unavailable|pacing|gpu_bound|queue_backpressure|mixed
    present_pipeline_measured: bool = False
    present_pipeline_frames: int = 0
    present_gpu_completion_ms: float = 0.0
    present_pending_release_ms: float = 0.0
    present_queued_buffer_ms: float = 0.0
    present_pipeline_class: str = "unavailable"
    present_pipeline_source: str = ""
    # A9：仅按时间窗重叠（aggregate_window）得到的 GPU 指标 → `_during` 后缀。
    # 同期 ≠ 同一帧：这些值不能当成「第 N 帧的渲染工作量」；按帧归因要走 token / fs.frame。
    gpu_read_bw_during: float = 0.0
    gpu_busy_avg_during: float = 0.0
    gpu_freq_min_during: float = 0.0
    fs_dc_avg: float = 0.0
    fs_batches_avg: float = 0.0
    fs_tris_avg: float = 0.0
    fs_verts_avg: float = 0.0
    fs_chars_avg: float = 0.0
    fs_skinned_avg: float = 0.0
    # A7 校准：渲染统计相对逻辑帧的偏移（帧）。dc/setpass/particles 用 fs.dc_frame
    # 直接对齐到其描述的逻辑帧；超预算帧上的这些值才是「大招段多了多少」的正确口径。
    fs_offset_frames: int = 1
    fs_offset_source: str = ""  # dc_frame_counter | fs.frame-offset | none
    fs_dc_over_budget: float = 0.0  # 超预算帧上的平均 Draw Calls
    fs_setpass_over_budget: float = 0.0  # 超预算帧上的平均 SetPass
    fs_particles_over_budget: float = 0.0  # 超预算帧上的平均粒子数
    fs_aligned_frames: int = 0  # 成功按帧对齐上渲染统计的帧数
    # B：应用帧 ↔ 显示帧 token 精确配对（游戏用 AChoreographer vsyncId 上报，JOIN 系统表）。
    display_frame_joined: int = 0  # 成功用 token JOIN 到显示帧的应用帧数
    display_jank_frames: int = 0  # 其中显示侧 jank 的帧数
    display_jank_ratio: float = 0.0
    display_on_time_ratio: float = 0.0
    display_token_source: str = ""  # 显示帧表来源 / 不可用原因
    # ---- A8 跨采集认同键 ----
    # scene_segment 是「段名」，scene_key 是「段名#出现次序」：同一局里第二次
    # boss_ult 不能和第一次合并，跨局对比也不能默认对到 #2 上。
    scene_key: str = ""
    # 本局 fs.seg 展开出的段区间（name/occurrence/key/start_ns/end_ns/帧数/超预算比）。
    segments: list[dict[str, Any]] = field(default_factory=list)
    # 线程按角色归一的计数（main/render/job_worker/loading/audio/system/other）；
    # 跨采集只能比角色，`utid` 出了这份 trace 就作废。
    thread_roles: dict[str, int] = field(default_factory=dict)
    # 长帧内主线程等待的唤醒源角色（纳秒），同样按角色归一后再跨局比。
    waker_roles: dict[str, int] = field(default_factory=dict)
    # 本局 trace 的文件内容哈希：证据可追溯要认「这份文件」，不是认标签。
    trace_content_hash: str = ""
    frame_source: str = ""
    setpass: float = 0.0
    particles: float = 0.0
    # Mali / Streamline hardware counters (vivo). 0 = unavailable.
    mali_utilization: float = 0.0
    mali_fragments: float = 0.0
    mali_tiler: float = 0.0
    mali_cycles: float = 0.0
    gpu_shader_active: float = 0.0  # Mali Shader Core「Any workload active」时间加权 cycles：填充/着色负载代理
    gpu_shader_ratio: float = 0.0  # shader_core_active / gpu_active：着色核心相对活跃度（跨局可比）
    gpu_fill_missing: str = ""  # 缺失的关键 GPU 计数器（逗号分隔），用于诚实说明不可判维度
    gpu_source: str = ""
    trace_path: str = ""  # 该局 Perfetto trace 路径，供内核 query 只读 SQL 直查
    # simpleperf 全局热点（`report --sort symbol`）：只作量级参考与加载类热点提示，
    # 不参与「帧 → 函数 → C# 方法」的帧级归因（后者见上面的 perf_* 字段）。
    top_functions: list[dict[str, Any]] = field(default_factory=list)
    thermal_throttled: bool = False
    thermal_peak_c: float = 0.0  # 峰值温度（佐证，来自 scripts/collect_thermal.py）
    thermal_status: str = ""  # Android Thermal Status 标签：NONE/LIGHT/MODERATE/...（佐证）
    notes: list[str] = field(default_factory=list)


@dataclass
class SuspiciousRange:
    device: str
    scene_segment: str
    pair_id: str  # e.g. baseline2_vs_session2
    baseline_session: str
    current_session: str
    consistent_across_sessions: bool
    thermal_note: str
    data_usable: bool
    triage_hint: str
    branch: Branch
    delta_summary: dict[str, float] = field(default_factory=dict)
    # 项目帧预算（ms/帧），用于上下文静态区展示与「超预算帧」口径一致化。
    frame_budget_ms: float = 0.0


@dataclass
class Evidence:
    evidence_id: str
    query: str
    trace_hash: str
    summary: str
    numbers: dict[str, float | str]


@dataclass
class FactItem:
    text: str
    evidence_ids: list[str] = field(default_factory=list)
    expected_if_true: str | None = None  # for pending


@dataclass
class FactBoard:
    confirmed: list[FactItem] = field(default_factory=list)
    excluded: list[FactItem] = field(default_factory=list)
    pending: list[FactItem] = field(default_factory=list)

    def has_progress_vs(self, other: FactBoard) -> bool:
        return (
            len(self.confirmed) > len(other.confirmed)
            or len(self.excluded) > len(other.excluded)
        )


@dataclass
class CausalHop:
    label: str
    evidence_id: str


@dataclass
class CausalChain:
    hops: list[CausalHop]
    conclusion: str


@dataclass
class KernelResult:
    status: str  # concluded | unfinished | handoff
    fact_board: FactBoard
    evidence: list[Evidence]
    chain: CausalChain | None = None
    message: str = ""
    rounds: int = 0


def to_session_summary(s: SessionMetrics) -> dict[str, Any]:
    """把 SessionMetrics 转成固定口径、类型稳定的摘要字典。

    用于每局输出摘要 JSON，便于将来 json2parquet.py 直接转 Parquet 喂 DuckDB，
    而不需要改分析逻辑。字段名、顺序、类型一经确定就不再随意变更。
    """
    return {
        # ---- 身份（字符串）----
        "device": str(s.device),
        "version": str(s.version),
        "session_id": str(s.session_id),
        "scene_segment": str(s.scene_segment),
        "scene_key": str(s.scene_key),
        "pair_id": str(getattr(s, "pair_id", "")),
        # ---- 可用性（布尔 / 字符串）----
        "usable": bool(s.usable),
        "unusable_reason": str(s.unusable_reason or ""),
        # ---- 帧指标（float / int）----
        "mean_frame_ms": float(s.mean_frame_ms),
        "p95_frame_ms": float(s.p95_frame_ms),
        "over_budget_ratio": float(s.over_budget_ratio),
        "frame_budget_ms": float(s.frame_budget_ms),
        "frame_count": int(s.frame_count),
        "long_frame_count": int(s.long_frame_count),
        "long_frame_threshold_ms": float(s.long_frame_threshold_ms),
        # ---- 等待占比（float，0..1）----
        "wait_present_ratio": float(s.wait_present_ratio),
        "wait_commands_ratio": float(s.wait_commands_ratio),
        "loading_overlap_ratio": float(s.loading_overlap_ratio),
        "runnable_ratio": float(s.runnable_ratio),
        "long_frame_wait_ratio": float(s.long_frame_wait_ratio),
        "long_frame_wait_present_ratio": float(s.long_frame_wait_present_ratio),
        "long_frame_wait_gpu_ratio": float(s.long_frame_wait_gpu_ratio),
        "long_frame_wait_gpu_known": bool(s.long_frame_wait_gpu_known),
        "long_frame_present_normal_ratio": float(s.long_frame_present_normal_ratio),
        "present_idle_ratio": float(s.present_idle_ratio),
        "present_pipeline_measured": bool(s.present_pipeline_measured),
        "present_pipeline_frames": int(s.present_pipeline_frames),
        "present_gpu_completion_ms": float(s.present_gpu_completion_ms),
        "present_pending_release_ms": float(s.present_pending_release_ms),
        "present_queued_buffer_ms": float(s.present_queued_buffer_ms),
        "present_pipeline_class": str(s.present_pipeline_class),
        # ---- 渲染计数器（float / int）----
        "fs_dc_avg": float(s.fs_dc_avg),
        "fs_batches_avg": float(s.fs_batches_avg),
        "fs_tris_avg": float(s.fs_tris_avg),
        "fs_verts_avg": float(s.fs_verts_avg),
        "fs_chars_avg": float(s.fs_chars_avg),
        "fs_skinned_avg": float(s.fs_skinned_avg),
        "setpass": float(s.setpass),
        "particles": float(s.particles),
        "fs_dc_over_budget": float(s.fs_dc_over_budget),
        "fs_setpass_over_budget": float(s.fs_setpass_over_budget),
        "fs_particles_over_budget": float(s.fs_particles_over_budget),
        "fs_aligned_frames": int(s.fs_aligned_frames),
        "fs_offset_frames": int(s.fs_offset_frames),
        # ---- Perf 归因（float / int / bool）----
        "perf_measured": bool(s.perf_measured),
        "perf_sample_total": int(s.perf_sample_total),
        "perf_sample_assigned": int(s.perf_sample_assigned),
        "perf_frame_count": int(s.perf_frame_count),
        "perf_over_budget_samples": int(s.perf_over_budget_samples),
        "perf_script_share": float(s.perf_script_share),
        "perf_gc_share": float(s.perf_gc_share),
        "perf_symbol_coverage": float(s.perf_symbol_coverage),
        "perf_script_ms": float(s.perf_script_ms),
        # ---- GPU 指标（float；`_during` = 时间窗重叠同期值，非同帧归因）----
        "gpu_read_bw_during": float(s.gpu_read_bw_during),
        "gpu_busy_avg_during": float(s.gpu_busy_avg_during),
        "gpu_freq_min_during": float(s.gpu_freq_min_during),
        "gpu_shader_active": float(s.gpu_shader_active),
        "gpu_shader_ratio": float(s.gpu_shader_ratio),
        # ---- 热/频率/内存（float / bool / 字符串）----
        "thermal_throttled": bool(s.thermal_throttled),
        "thermal_peak_c": float(s.thermal_peak_c),
        "cpu_freq_ratio": float(s.cpu_freq_ratio),
        "memory_pressure": float(s.memory_pressure),
        "thermal_status": str(s.thermal_status),
        # ---- 显示帧对齐（int / float）----
        "display_frame_joined": int(s.display_frame_joined),
        "display_jank_frames": int(s.display_jank_frames),
        "display_jank_ratio": float(s.display_jank_ratio),
        "display_on_time_ratio": float(s.display_on_time_ratio),
        # ---- 元数据（字符串）----
        "trace_path": str(s.trace_path),
        "trace_content_hash": str(s.trace_content_hash),
        "frame_source": str(s.frame_source),
        "perf_source": str(s.perf_source),
        "gpu_source": str(s.gpu_source),
        "gpu_fill_missing": str(s.gpu_fill_missing),
        "clock_hit_rate": float(s.clock_hit_rate if s.clock_hit_rate is not None else 0.0),
        "fs_offset_source": str(s.fs_offset_source),
        # ---- 附注（字符串列表）----
        "notes": [str(n) for n in (s.notes or [])],
    }
