# perf-agent-mvp

文档《让AI查游戏掉帧：架构怎么搭》的可运行复现：**确定性外壳 + 单 Agent 下钻内核**。

本 MVP 同时保留两条链路：**合成 6 局演示**和**真实采集导入**。

1. 外壳：批量对比 → 有效性过滤 → 分诊 → 产出可疑区间  
2. 内核：假设 → 预期证据 → 只读查询 → 更新事实板 → 因果链校验  
3. 报告：数字按证据 query 语义从证据库取，不再绑定 `ev_1/ev_2` 固定 ID

## 快速跑

```powershell
cd D:\perf-agent-mvp
python -m pip install -r requirements.txt
python scripts/run_demo.py
```

报告输出：`outputs/report.md`

## 可选：接真实 LLM

默认用内置 **规则规划器**（离线可复现）。若要接模型：

```powershell
$env:PERF_AGENT_LLM = "openai"   # 或 anthropic
$env:OPENAI_API_KEY = "..."      # / ANTHROPIC_API_KEY
python scripts/run_demo.py
```

当前 LLM 适配是薄封装：把事实板 + 手册交给模型选下一步工具；校验与退出仍由代码决定。

## 接真实采集数据（最小闭环）

真实数据走 `scripts/run_session.py`，每局目录至少包含：

```text
data/sessions/<session_id>/
  meta.yaml                  # session_id / apk_label / package / machine / scene
  system.perfetto-trace      # Perfetto 采集
  perfetto_manifest.json     # 可选；多文件合并与 BOOTTIME 对齐
  simpleperf/perf.data       # 可选；没有则 CPU 栈和根因证据不可用
  symbols/                   # 可选；simpleperf 符号目录
  snapdragon/*.csv           # 可选；GPU Busy/带宽/频率
```

`meta.yaml` 的 `apk_label` 用 `baseline` 或 `current` 区分版本；`machine` 用同一个值表示同一台设备。`scene` 建议固定成同一个段名，例如 `boss_fight`。Snapdragon 若导出的是 PC 绝对时间，可在 `meta.yaml` 增加 `pc_to_phone_offset_ns`；若时间列单位不明确，增加 `snapdragon_time_unit: ms` 或 `snapdragon_time_base: relative`。

Boss Room 的测试包建议开启 `FS_PROBE` 构建：trace 里的 `fs.frame` 会作为首选帧窗口，`fs.dc/fs.setpass/fs.particles` 会进入 GPU 证据。即使 release IL2CPP 没有 `Gfx.WaitForPresent` slice，也能靠这些计数器做基线对比。先检查现有双包和符号包：

```powershell
python scripts/check_bossroom_pair.py
```

采集时用不同的 session 目录和 `apk_label` 区分 baseline/current；也可以直接覆盖标签/设备/场景：

```powershell
python scripts/run_session.py data/sessions/current_xxx --apk-label current --machine mid --scene boss_fight
```

```powershell
python scripts/run_session.py `
  data/sessions/baseline1_xxx data/sessions/current1_xxx `
  --trace-processor D:\AndroidPerfTools\Perfetto\trace_processor_shell.exe `
  --output outputs/real-report.md
```

当前接入会从 Perfetto 取游戏帧、WaitForPresent / WaitForCommands / Runnable 和 GPU 计数器，从 simpleperf 取热点并读取 manifest 时钟偏移，从 Snapdragon CSV 取按帧窗口时间加权的 GPU Busy/读写带宽/频率。Perfetto `clock_snapshot` 用来算 REALTIME/MONOTONIC → BOOTTIME；Snapdragon 相对时间、PC 绝对时间都会先换算到 BOOTTIME 再和帧窗口对齐。若 trace 里没有足够的游戏帧或 Unity 线程，会标记该局不可用，不会硬编结论。

> Boss Room 当前包实际走 **Vulkan**；Snapdragon Profiler 抓 GPU 计数器或 API Trace 时选 **Vulkan**，不要选 OpenGL。

## 目录

| 路径 | 作用 |
|------|------|
| `src/perf_agent/models.py` | 可疑区间 / 证据 / 事实板 / 因果链 |
| `src/perf_agent/shell/` | 步骤 1–5（规则）；`triage.route_branch` 按 WaitPresent / WaitCommands / Loading / Runnable 分诊 |
| `src/perf_agent/kernel/causes_taxonomy.py` | 掉帧原因全谱（GPU/CPU/Loading/Scheduler 子原因，不限于参考文档四信号） |
| `src/perf_agent/kernel/manuals.py` | 四本排查手册（嵌入对应子原因表；进核只加载一本） |
| `src/perf_agent/kernel/` | 步骤 6 循环 + 各分支规则规划器 + 只读工具 |
| `src/perf_agent/ingest/` | Perfetto / simpleperf / Snapdragon 导入、BOOTTIME 对齐、帧窗口聚合 |
| `data/fixtures/` | 合成 6 局指标 |
| `scripts/run_demo.py` | 合成数据端到端演示 |
| `scripts/run_session.py` | 真实采集目录端到端分析 |
| `tests/test_route_and_manuals.py` | 路由信号与手册覆盖冒烟测试 |
| `tests/test_report_branches.py` | 四分支报告无固定证据 ID 回归测试 |
