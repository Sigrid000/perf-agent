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
    gpu_read_bw: float = 0.0
    gpu_busy_avg: float = 0.0
    gpu_freq_min: float = 0.0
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
    # B：应用帧 ↔ 显示帧 token 精确配对（游戏用 FrameTimingManager 上报 token，JOIN 系统表）。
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
