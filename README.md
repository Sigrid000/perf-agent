# perf-agent-mvp

查游戏掉帧，能不能交给 AI 来做——本仓库是围绕这个想法落地的 Agent。

**不能**把采集好的性能数据直接丢给模型：原始 Perfetto / simpleperf 上下文会爆。  
**原则：程序能担保、能存的，不要交给模型去记。** 给 AI 查询工具即可——Perfetto Trace Processor 把 trace 变成可 SQL 的表；封装明确工具与语句后，模型只吃结构化结果，从不碰原始 trace。

外壳用固定规则完成多局对比与分诊；内核用受证据门控的 ReAct 循环下钻根因；报告结构固定，数字一律从证据库取值，模型不得自编。

- **baseline**：改动前性能正常的版本  
- **current**：当前性能有问题的版本  

演示场景：Unity 开源样例 **Boss Room**（IL2CPP Android）。真机验证主要在 vivo X300 Pro；其他机型可能有未覆盖的兼容问题。

---

## 主流程

| 步骤 | 做什么 | 谁做 |
|------|--------|------|
| 1 | 接收采集集 | **固定规则** |
| 2 | 判断数据能不能用 | **固定规则** |
| 3 | 时间对齐、符号还原、整理成可查询指标表 | **固定规则** |
| 4 | current vs baseline：回退在哪、几局偏离 | **固定规则** |
| 5 | 初步分诊：GPU / CPU / Loading / Scheduler | **固定规则** |
| 6 | 下钻找根因 | **要模型**（ReAct） |
| 7 | 写报告 | 结构固定，措辞生成；数字由代码填 |

### 多局策略

一局录制随机性大，所以 **3× baseline + 3× current**。用均值 / P95 / 超预算帧占比看每局回退：

- **仅一局偏离**：先当环境噪声；能查清外部原因则结束，查不清则加测  
- **三局都偏离**：挑一局深挖 → 另两局定点验证 → 一致则结束，否则继续分析  

### 报告形态（示例）

```text
三局高端机都超 60fps 预算
- 深挖「current1 vs baseline1」：主线程在等 GPU（证据_1）；
  GPU 带宽 / texture stall 高于基线
- 对应新增大量半透明粒子效果相关行（证据_2）
- 已排除：脚本耗时（证据_3）、GC（证据_4）
- 对局1、对局3 定点验证一致（证据_5, 证据_6）
```

---

## 架构（外壳包内核）

```text
采集目录 / 合成 fixture
        │
        ▼
  ingest（Perfetto / simpleperf / Streamline|Snapdragon）
        │  → SessionMetrics（固定口径）
        ▼
  shell：批量对比 → 有效性过滤 → 分诊
        │  → SuspiciousRange（cpu / gpu / loading / scheduler）
        ▼
  kernel：假设 → 预期证据 → 只读工具 → 更新事实板 → 校验因果链
        │
        ▼
  report：数字按证据 query 语义填充 → outputs/*.md
```

| 层 | 职责 |
|----|------|
| **外壳** `shell/` | 0 Token：聚合、回归候选、分支路由 |
| **内核** `kernel/` | 循环下钻；退出条件与证据校验由代码判定 |
| **护栏** `guard/` | 证据落库、运行日志、只读沙箱 |
| **LLM** `llm/` | 可选；未配置时用规则规划器 |

---

## 可选：接真实 LLM

```powershell
$env:PERF_AGENT_LLM = "openai"       # 或 anthropic / deepseek
$env:OPENAI_API_KEY = "..."          # / ANTHROPIC_API_KEY / DEEPSEEK_API_KEY
python scripts/run_demo.py
```

模型只负责在手册与事实板上选下一步工具；schema 校验、证据门控、退出条件仍由代码决定。失败自动回退 `RulePlanner`。详见 [`docs/接入DeepSeek.md`](docs/接入DeepSeek.md)、[`.env.example`](.env.example)。

```powershell
python scripts/llm_ollama_smoke.py
```

---

## 真机采集 → 分析

### 1. 配置本机工具路径（不要写死盘符进仓库）

```powershell
$env:PERF_AGENT_TOOLS_ROOT = "C:\path\to\AndroidPerfTools"
$env:PERF_AGENT_TRACE_PROCESSOR = "$env:PERF_AGENT_TOOLS_ROOT\Perfetto\trace_processor_shell.exe"
$env:PERF_AGENT_BUILD_DIR = "C:\path\to\BossRoom\Builds\Android"
# 完整列表见 .env.example
```

也可在调用时显式传 `--trace-processor <path>`。

### 2. 每局目录约定

```text
data/sessions/<session_id>/
  meta.yaml                  # session_id / apk_label / package / machine / scene
  system.perfetto-trace      # Perfetto
  simpleperf/perf.data       # 可选；无则 CPU 栈证据不可用
  symbols/                   # 可选；IL2CPP 符号
  snapdragon/*.csv           # 可选；Adreno GPU
  # 或 Streamline / gatord 导出的 Mali CSV
```

`apk_label`：`baseline` 或 `current`；同一台机用同一个 `machine`；场景段建议固定（如 `boss_fight`）。

### 3. 常用脚本

| 脚本 | 做什么 | 何时用 |
|------|--------|--------|
| `scripts/run_demo.py` | 合成 6 局端到端 | 快速验证外壳+内核+报告 |
| `scripts/run_session.py` | 真实 session 目录归约+对比+下钻 | 有采集数据后的主入口 |
| `scripts/check_bossroom_pair.py` | 检查 baseline/current APK 与符号包 | 打包后、采集前 |
| `scripts/build_bossroom.ps1` | Unity IL2CPP 出包 + 符号归档 | 需要新包时 |
| `scripts/archive_symbols.ps1` / `symbolize_perf.ps1` | 符号归档 / perf 符号化 | 栈要可读时 |
| `scripts/device_capture_full.sh` | 设备侧三件套采集骨架 | 真机一轮采集 |
| `scripts/capture_vivo.ps1` / `capture_vivo_3runs.ps1` | 主机侧编排多局采集 | 批量复现实验 |
| `scripts/capture_one.ps1` / `capture_three_tools.ps1` / `smoke_run.ps1` | 单局 / 三工具 / 冒烟采集 | 调试采集链路 |
| `scripts/trace_health.py` | 体检 trace 里关键信号是否存在 | 采集后先看病 |
| `scripts/long_frame_attrib.py` | 长帧 vs 正常帧归因对照 | 人工深挖辅助 |
| `scripts/verify_token_join.py` | 帧窗口 token 对齐自检 | 对齐/join 回归 |
| `scripts/llm_ollama_smoke.py` | 本地/远程 LLM 连通 | 接模型前 |

排障/探针类（`scripts/_*.py`、`_*.sh`、`_dump_gpu_db.py` 等）默认保留，用于核对 APC/Streamline/gatord；日常分析不必先跑它们。更细的采集约定见 [`docs/录制脚本.md`](docs/录制脚本.md)、[`docs/采集规范-v2.md`](docs/采集规范-v2.md)。

### 4. 分析命令示例

```powershell
python scripts/check_bossroom_pair.py

python scripts/run_session.py `
  data/sessions/baseline1_xxx data/sessions/current1_xxx `
  --trace-processor $env:PERF_AGENT_TRACE_PROCESSOR `
  --output outputs/real-report.md
```

可覆盖标签：

```powershell
python scripts/run_session.py data/sessions/current_xxx `
  --apk-label current --machine mid --scene boss_fight
```

Boss Room 建议开启 `FS_PROBE` 构建：`fs.frame` 作帧窗口，`fs.dc` / `fs.setpass` / `fs.particles` 进 GPU 证据。Vulkan 包用 Snapdragon 时选 **Vulkan**，不要选 OpenGL。

---

## 目录导览

| 路径 | 作用 |
|------|------|
| `src/perf_agent/models.py` | 可疑区间 / 证据 / 事实板 / 因果链 |
| `src/perf_agent/shell/` | 步骤 1–5（规则外壳） |
| `src/perf_agent/kernel/` | 步骤 6 循环、手册、只读工具、原因谱系 |
| `src/perf_agent/ingest/` | 导入、BOOTTIME 对齐、单局归约 |
| `src/perf_agent/report.py` | 报告渲染（数字来自证据） |
| `data/fixtures/` | 合成演示数据 |
| `eval/harness.py` | 合成突变评测 |
| `tests/` | 路由、证据门控、报告分支等回归 |
| `docs/` | 采集规范、面试要点、LLM 接入等 |

---

## 诚实边界

**已落地**

- 多局批量对比 → 噪声过滤 → 分诊 → 单 Agent 下钻
- 证据 ID / 事实板 / 因果链校验；报告占位符由代码填数
- Perfetto + simpleperf + Snapdragon CSV / ARM Streamline（Mali）
- 可选 LLM 规划器（OpenAI / Anthropic / DeepSeek 兼容接口）

**Todo**

- 根据关联代码、资产、提交进一步定位问题点（git / svn）
- 多 Agent 提升效率
- LangGraph 等第三方框架（当前为自研循环）
- PerfDog（收费，不接入；热信号用本机 freq 等替代）

---

## 测试

```powershell
python -m pytest tests -q
```
