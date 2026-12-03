"""
Game frame-drop cause taxonomy (mobile / Unity-first, engine-agnostic where possible).

Sources synthesized for routing/manuals (not limited to the sample doc):
- Unity mobile perf guidance: WaitForPresent vs WaitForCommands, GC, overdraw, shaders
- Android game performance docs: GPU-bound vs CPU-bound frame markers
- Common production hitches: thermal, shader/PSO compile, streaming, UI Canvas, physics,
  animation, networking, memory pressure, IO, vsync/pacing, lock contention

Top-level Branch stays small (one manual loaded). Fine-grained causes live here and are
referenced inside each manual / optional LLM context.
"""

from __future__ import annotations

from dataclasses import dataclass

from perf_agent.models import Branch


@dataclass(frozen=True)
class Cause:
    id: str
    branch: Branch
    title: str
    typical_signals: str
    expected_evidence: str
    notes: str = ""


# --- Exhaustive-enough catalog (production triage checklist) ---

CAUSES: tuple[Cause, ...] = (
    # ===== GPU =====
    Cause(
        "gpu.overdraw_transparent",
        Branch.GPU,
        "半透明/粒子过度绘制",
        "WaitForPresent↑; particles/setpass↑; GPU busy↑; 带宽↑",
        "大招/特效段 particles、半透明 pass、gpu_read_bw_during 相对基线升高；脚本/GC 不解释",
        "手游最常见之一；全屏软粒子极易命中",
    ),
    Cause(
        "gpu.fillrate_resolution",
        Branch.GPU,
        "填充率/分辨率过高",
        "WaitForPresent↑; 分辨率/MSAA/后处理重; GPU busy 高但 DC 未必暴涨",
        "同资产下降低分辨率或关闭 MSAA/后处理后面时明显下降",
        "长时间战斗后变差要同时怀疑热降频",
    ),
    Cause(
        "gpu.bandwidth_texture",
        Branch.GPU,
        "带宽/大纹理/频繁 Resolve",
        "gpu_read_bw_during / 写带宽↑; 大 RT/多相机; 贴图流式尖峰",
        "带宽 counter 与帧超时对齐；贴图尺寸/格式相对基线变差",
    ),
    Cause(
        "gpu.drawcall_setpass",
        Branch.GPU,
        "DrawCall / SetPass / 材质切换过多",
        "dc/setpass↑; RT Camera.Render 久; 有时伴随 WaitForCommands",
        "setpass/batches 相对基线升高；合批/SRP Batcher 失效线索",
        "若主因是主线程提交命令，可能同时走 CPU 信号",
    ),
    Cause(
        "gpu.shader_alu",
        Branch.GPU,
        "Shader 计算过重（ALU/寄存器）",
        "GPU busy 高、带宽未必高; 复杂 lit/特效 shader",
        "同场景简化 shader 或降变体后面时下降；GPU counter 偏计算",
    ),
    Cause(
        "gpu.vsync_pacing",
        Branch.GPU,
        "VSync / 帧节奏等待（非算力不足）",
        "WaitForTargetFPS / Present 等待; 帧时贴近 vsync 整数倍",
        "关闭/放宽目标帧或看 pacing 后「等待」消失且 GPU busy 不高",
        "要与真 GPU bound 区分：busy 低却在等 Present",
    ),
    Cause(
        "gpu.driver_spike",
        Branch.GPU,
        "驱动/编译管线偶发尖刺",
        "单帧极端尖刺; 与首次出现某材质/特效对齐",
        "尖刺可复现于首次路径；预热后消失",
    ),
    # ===== CPU =====
    Cause(
        "cpu.main_script",
        Branch.CPU,
        "主线程游戏逻辑过重",
        "WaitForCommands↑; script_ms↑; Update/AI/查询热点",
        "script_ms 与业务符号相对基线升高；WaitPresent 不主导",
    ),
    Cause(
        "cpu.gc_alloc",
        Branch.CPU,
        "GC / 托管分配尖刺",
        "gc_ratio↑; alloc/frame↑; GC.Collect 栈",
        "分配与 GC 暂停与掉帧对齐；跨局或段内可复现",
        "字符串/装箱/LINQ/GetComponent 每帧是高发",
    ),
    Cause(
        "cpu.physics",
        Branch.CPU,
        "物理模拟过重",
        "physics_ms↑; FixedUpdate/Physics.Simulate 热点",
        "physics_ms 相对基线升高；碰撞体/射线数量线索",
    ),
    Cause(
        "cpu.animation_skinning",
        Branch.CPU,
        "动画/蒙皮 CPU 开销",
        "anim_ms↑; 可见 skinned 数↑; MeshSkinning 热点",
        "anim_ms/skinned 相对基线升高；GPU skinning 开关对比",
    ),
    Cause(
        "cpu.ui_canvas",
        Branch.CPU,
        "UI Canvas 重建/ fortify",
        "ui_rebuild_ms↑; Canvas.BuildBatch / 重建标记",
        "UI 重建与掉帧对齐；脏 Canvas 数量相对基线升高",
    ),
    Cause(
        "cpu.rendering_submit",
        Branch.CPU,
        "主线程渲染提交过重（非 GPU 画不动）",
        "Camera.Render 在主线程久; WaitForCommands; DC 提交多",
        "主线程渲染提交时间↑且 GPU busy 未必打满",
        "Timeline 上要区分 Camera.Render vs Present 等待",
    ),
    Cause(
        "cpu.jobs_worker",
        Branch.CPU,
        "Job/工作线程失衡或主线程等 Job",
        "主线程等 job handle; worker 不均; 同步点",
        "等待 Job 完成与长帧对齐；去掉 Complete() 尖刺后改善",
    ),
    Cause(
        "cpu.networking",
        Branch.CPU,
        "网络主线程处理过重",
        "net_ms↑; 收发包/序列化在主线程",
        "net_ms 与尖刺对齐；挪出主线程或降频后改善",
    ),
    Cause(
        "cpu.lock_contention",
        Branch.CPU,
        "锁竞争/同步阻塞",
        "主线程 blocked on futex/lock; 非 Runnable 久而是 Sleeping 等锁",
        "锁等待栈与掉帧对齐；与 Runnable 排队区分",
    ),
    # ===== LOADING / STREAMING / HITCH =====
    Cause(
        "load.sync_scene_asset",
        Branch.LOADING,
        "同步场景/资源加载撞帧",
        "loading_overlap_ratio↑; LoadScene/ReadObject/Resources.Load",
        "长帧与加载 marker 时间重叠；战斗段不应出现同步 Load",
    ),
    Cause(
        "load.shader_pso_compile",
        Branch.LOADING,
        "Shader / PSO / 变体运行时编译",
        "shader_compile_ratio↑; 首次出现某效果时大卡",
        "Log shader compile / 预热后尖刺消失；与首次路径绑定",
        "手游大卡顿高发；应预热而非当持续 GPU bound",
    ),
    Cause(
        "load.texture_streaming",
        Branch.LOADING,
        "贴图流式/上传尖峰",
        "AsyncUpload / streaming; IO 与带宽尖峰",
        "上传/流式与长帧对齐；预算或预加载后改善",
    ),
    Cause(
        "load.instantiate_spike",
        Branch.LOADING,
        "Instantiate/销毁尖峰",
        "实例化峰值; 分配↑; 与技能/刷怪对齐",
        "对象池化后面时下降；尖刺与生成事件对齐",
    ),
    Cause(
        "load.io_wait",
        Branch.LOADING,
        "磁盘/IO 等待",
        "io_wait_ratio↑; 读盘阻塞",
        "IO wait 与长帧对齐；换本地缓存/预读后改善",
    ),
    # ===== SCHEDULER / SYSTEM / THERMAL =====
    Cause(
        "sys.runnable_starve",
        Branch.SCHEDULER,
        "关键线程 Runnable 抢不到核",
        "runnable_ratio↑; 其他进程占核",
        "Runnable 高且 WaitPresent/Commands/Loading 不强；后台干扰线索",
    ),
    Cause(
        "sys.thermal_throttle",
        Branch.SCHEDULER,
        "热降频 / 持续掉帧",
        "thermal_throttled; cpu_freq_ratio↓; 越打越卡",
        "频率下降与掉帧对齐；降温/降负载后恢复；忌当代码回归硬解",
        "外壳应优先建议重测；可与 WaitForPresent 同时出现",
    ),
    Cause(
        "sys.power_mode",
        Branch.SCHEDULER,
        "省电策略/功率墙",
        "插电前后差异; 频率帽",
        "同包同路径插电对比帧时；省电模式可复现",
    ),
    Cause(
        "sys.big_little",
        Branch.SCHEDULER,
        "大小核亲和异常",
        "关键线程跑小核; Runnable/频率怪",
        "亲和/调度统计显示关键线程在小核；绑大核后改善",
    ),
    Cause(
        "sys.memory_pressure",
        Branch.SCHEDULER,
        "内存压力/回收/抖动",
        "memory_pressure↑; 杀进程风险; 卡顿伴随 RSS 顶",
        "内存高压与掉帧对齐；可能间接触发 GC/IO；先稳内存再谈逻辑",
        "细查时可再转入 CPU.gc 或 LOADING.io",
    ),
)


def causes_for(branch: Branch) -> list[Cause]:
    return [c for c in CAUSES if c.branch == branch]


def taxonomy_markdown(branch: Branch | None = None) -> str:
    """Compact checklist for manuals / LLM context."""
    items = causes_for(branch) if branch else list(CAUSES)
    lines = ["| ID | 标题 | 典型信号 | 预期证据 |", "|---|---|---|---|"]
    for c in items:
        lines.append(
            f"| `{c.id}` | {c.title} | {c.typical_signals} | {c.expected_evidence} |"
        )
    return "\n".join(lines)


def all_cause_ids() -> list[str]:
    return [c.id for c in CAUSES]
