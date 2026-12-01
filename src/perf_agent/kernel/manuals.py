from __future__ import annotations

from perf_agent.kernel.causes_taxonomy import taxonomy_markdown
from perf_agent.models import Branch

# 进内核只加载一本。手册 = 分诊入口 + 假设写法 + 查询顺序 + 完整子原因表 + 坑。
# 子原因不限于参考文档四条信号，见 causes_taxonomy.py。


def _manual(title: str, body: str, branch: Branch) -> str:
    return (
        f"# {title}\n\n"
        f"{body.strip()}\n\n"
        f"## 本分支子原因全表（选型时从中挑 2～4 个写预期）\n\n"
        f"{taxonomy_markdown(branch)}\n"
    )


MANUALS: dict[Branch, str] = {
    Branch.GPU: _manual(
        "GPU 排查手册（算力/带宽/呈现等待）",
        """
## 入口信号（何时进本手册）
- 主线程频繁 `Gfx.WaitForPresent` / `WaitForPresentOnGfxThread`，占帧比相对基线升高
- 时间线上主线程「空白」同时渲染侧在 `PresentFrame` / GPU busy
- 注意：热降频后也会表现为 WaitForPresent↑——先看外壳热门槛与 `cpu_freq_ratio`

## 每轮工作法
1. 从子原因表挑 **2～4** 个可能原因，各写「若成立应看到什么」
2. 选一条**最能区分**的查询（先预期再查）
3. 更新事实板：确认 / 排除；热点必须并排基线

## 推荐区分顺序
1. `compare_wait_present` — 确认在等呈现/GPU
2. `compare_runnable` / 热标记 — 排除「其实是降频装成 GPU」
3. `compare_perf_frames` / `frame_samples` — 逐帧排除脚本/GC（C# 方法级）
4. `compare_gpu_stats` — 带宽 / SetPass / 粒子（过度绘制、特效）
5. 有 counter 时看 GPU busy vs 带宽：busy 高带宽低偏 ALU；带宽高跟填充/贴图
6. `present_idle_ratio` 高且 GPU busy 低 → 偏向 VSync/pacing，而非填不满
7. `spot_check_other_sessions`

## 因果链模板
超预算帧 → WaitForPresent（且非纯 pacing）→ GPU 指标相对基线恶化
→ 排除脚本/GC/降频 → 落到具体子原因（粒子/分辨率/带宽/SetPass/shader）→ 跨局一致

## 坑
- 空白主线程 ≠ 可删逻辑；可能只是等 GPU
- 基线热点本来就高；必须差分
- 越打越卡优先热/功率，不要只盯特效
""",
        Branch.GPU,
    ),
    Branch.CPU: _manual(
        "CPU 排查手册（主线程/提交/GC/子系统）",
        """
## 入口信号
- 渲染线程 `Gfx.WaitForCommands`↑（等主线程交命令）
- 或 WaitPresent 不主导，但 script / GC / physics / anim / UI / net / alloc 相对基线变差
- Timeline：主线程忙、`Camera.Render` 提交久，而 GPU Present 并不慢

## 每轮工作法
从子原因表选 2～4 个（逻辑 / GC / 物理 / 动画 / UI / 提交 / Job / 网络 / 锁），写预期后查询。

## 推荐区分顺序
1. `compare_wait_commands` — 确认 RT 在等 GT
2. `compare_wait_present` — 排除纯 GPU
3. `compare_perf_frames` + alloc — 逐帧看逻辑 vs GC
4. `compare_cpu_subsystems` — physics / anim / ui / net 谁抬升
5. `compare_top_functions` — 新符号必须对基线
6. 锁 vs Runnable：等锁是 blocked；抢核是 Runnable（后者应改 Scheduler）
7. `spot_check_other_sessions`

## 因果链模板
超预算帧 → WaitForCommands 或主线程繁忙 → 子系统/GC/新符号相对基线恶化
→ 排除纯 GPU → 关联提交 → 跨局验证

## 坑
- WaitForCommands 高说明饿的是 RT，根因在主线程做了什么
- GC 单局尖刺可能偶发；看分配速率与跨局
- UI 重建、物理、动画容易被「总 script_ms」掩盖，要看分项
""",
        Branch.CPU,
    ),
    Branch.LOADING: _manual(
        "Loading / 卡顿排查手册（加载·编译·流式·IO）",
        """
## 入口信号
- 长帧与加载窗重叠（`loading_overlap_ratio`↑）
- 或 `shader_compile_ratio`↑ / 首次特效大卡
- 或 IO wait / AsyncUpload / Instantiate 尖峰
- 特征常是**尖刺卡顿**，不是整段持续 GPU bound

## 每轮工作法
区分：同步加载、Shader/PSO 编译、贴图流式、实例化尖峰、纯 IO。先写预期再查。

## 推荐区分顺序
1. `compare_loading_overlap` — 与加载 marker 是否重叠
2. `compare_hitch_sources` — shader_compile / io_wait / alloc 尖峰
3. `compare_top_functions` — Load/ReadObject/Shader/AsyncUpload/Instantiate
4. `compare_wait_present` + `compare_wait_commands` — 排除误判持续 GPU/CPU 回归
5. 若只在段首：把窗口拆成「加载段」vs「战斗段」，勿与 boss_ult 混谈

## 因果链模板
超预算长帧 → 与加载/编译/IO 重叠 → 对应符号或 compile 比升高
→ 排除持续 GPU/CPU 逻辑回归 → 预热/预加载/对象池/移出战斗段

## 坑
- 运行时编 shader 会被误当成「特效太重」；预热后消失即证伪
- 异步加载仍可能打主线程（回调、实例化）
- 冷启动首局不可与热身局直接比
""",
        Branch.LOADING,
    ),
    Branch.SCHEDULER: _manual(
        "Scheduler / 系统排查手册（调度·热·功率·内存压）",
        """
## 入口信号
- 关键线程长时间 **Runnable**（想跑没核）
- `thermal_throttled` / `cpu_freq_ratio` 明显下降（越打越卡）
- `memory_pressure` 高引发系统性卡顿
- WaitPresent/Commands/Loading 都不强，却仍掉帧

## 每轮工作法
先热/功率门槛，再 Runnable/抢核，再内存压；排除 GPU/CPU/Loading 强信号。

## 推荐区分顺序
1. 热标记 / `compare_runnable`（含 thermal、cpu_freq_ratio）
2. 若热/降频：**停止代码根因下钻**，建议降温/降负载重测
3. `compare_wait_present` / `wait_commands` / `loading_overlap` — 排除更具体分支
4. `compare_memory_pressure` — 内存压是否主导
5. 插电 vs 电池、清后台对比（环境因素）

## 因果链模板
超预算帧 → Runnable↑ 或 频率↓ 或 内存压↑ → 排除 WaitPresent/Commands/Loading
→ 指向抢核/降频/功率墙/内存 → 控环境重测或系统侧处理

## 坑
- Runnable ≠ Sleeping（等锁）；也 ≠ WaitForPresent（等 GPU）
- 降频局不要硬安到某次特效提交
- WaitForPresent 与热降频可同时出现：先热后 GPU
""",
        Branch.SCHEDULER,
    ),
}


def manual_for(branch: Branch) -> str:
    return MANUALS[branch]
