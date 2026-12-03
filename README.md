# perf-agent-mvp

**Deterministic shell + single-agent drill-down for Android game frame drops.**

用规则外壳先把多局采集压成可比指标、分诊瓶颈；再用受证据门控的 Agent 内核下钻根因；报告里的数字一律从证据库取值，模型不得自编。

演示场景：Unity 开源样例 **Boss Room**（IL2CPP Android），对比 baseline / current 各多局 Boss 战采集。

---

## 30 秒跑通（合成数据，无需真机）

```powershell
cd <repo>
python -m pip install -r requirements.txt
python scripts/run_demo.py
```

控制台会打印外壳结论与每个下钻方向的状态；Markdown 报告写到：

```text
outputs/report.md
```

默认走内置 **RulePlanner**（离线可复现，不消耗 API）。fixture 在 [`data/fixtures/boss_room_mid.json`](data/fixtures/boss_room_mid.json)：中端机粒子回归 + 一局降频不可用。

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

冒烟：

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

**本仓库已落地**

- 多局批量对比 → 噪声过滤 → 分诊 → 单 Agent 下钻
- 证据 ID / 事实板 / 因果链校验；报告占位符由代码填数
- Perfetto + simpleperf + Snapdragon CSV / ARM Streamline（Mali）
- 可选 LLM 规划器（OpenAI / Anthropic / DeepSeek 兼容接口）

**架构讨论里有、MVP 未做（勿写成已交付）**

- IM / Web / CI 交互层
- MCP 工具层、DuckDB 跨机仓、经验卡知识库
- LangGraph 等第三方 Agent 框架（本项目是自研循环）
- PerfDog（收费，不接入；热信号用本机 freq 等替代）

面试向细拆见 [`docs/项目结构与面试要点.md`](docs/项目结构与面试要点.md)。

---

## 测试

```powershell
python -m pytest tests -q
```
