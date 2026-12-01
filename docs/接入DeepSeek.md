# 接入 DeepSeek 到内核

内核的 `LlmPlanner`（`src/perf_agent/kernel/planner.py`）新增 `deepseek` provider，走 DeepSeek 的 **OpenAI 兼容接口**（`https://api.deepseek.com`），与参考文档一致。

## 1. 安装依赖

```powershell
pip install openai
```

## 2. 设置环境变量

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `PERF_AGENT_LLM` | 是 | （空=规则模式） | 设为 `deepseek` 才启用大模型 |
| `DEEPSEEK_API_KEY` | 是 | 无 | 你的 DeepSeek API Key（手动填） |
| `PERF_AGENT_MODEL` | 否 | `deepseek-chat` | 模型名；可用 `deepseek-reasoner`（带思维链），或参考文档里的 `deepseek-flash` |
| `PERF_AGENT_DEEPSEEK_BASE_URL` | 否 | `https://api.deepseek.com` | 接口地址 |
| `PERF_AGENT_DEEPSEEK_THINKING` | 否 | `1`（开） | 设为 `0` 关闭 `reasoning_effort`/`thinking`（`deepseek-chat` 不支持时用） |
| `PERF_AGENT_REASONING_EFFORT` | 否 | `high` | 思维投入程度（仅 thinking 开启时生效） |

PowerShell 示例：

```powershell
$env:PERF_AGENT_LLM = "deepseek"
$env:DEEPSEEK_API_KEY = "<你的 key>"
$env:PERF_AGENT_MODEL = "deepseek-chat"   # 或 deepseek-reasoner / deepseek-flash
```

## 3. 调用方式

内核每轮下钻时 `make_planner(...)` 检测到 `PERF_AGENT_LLM=deepseek` 就会用 `LlmPlanner`；失败（无 key / 网络 / 返回非 JSON）自动回退到 `RulePlanner`，不会中断分析。

直接跑分析即可：

```powershell
python scripts\run_session.py "data\sessions\vivo_current_r1_20261129_012345" --budget-ms 8.33 --output outputs\report.md
```

`LlmPlanner` 把「可疑区间 + 手册 + 事实板 + 已有证据 + 可用工具」拼成上下文（见 `llm/context.py`），要求模型只输出 JSON 计划（`kind/tool/hypothesis/expected_evidence/conclusion_text/hop_evidence`），再由 `llm/schema.py` 校验。

## 4. 冒烟测试（填好 key 后）

```powershell
$env:PERF_AGENT_LLM = "deepseek"
$env:DEEPSEEK_API_KEY = "<你的 key>"
python -c "from openai import OpenAI; import os; c=OpenAI(api_key=os.environ['DEEPSEEK_API_KEY'], base_url='https://api.deepseek.com'); r=c.chat.completions.create(model='deepseek-chat', messages=[{'role':'user','content':'reply OK'}], temperature=0); print(r.choices[0].message.content)"
```

## 5. 注意

- `reasoning_effort` / `thinking` 只对**推理型**模型有意义；若用 `deepseek-chat` 且接口报错，设 `PERF_AGENT_DEEPSEEK_THINKING=0`。
- 返回内容优先取 `message.content`；若为空（部分推理模型把答案放在 `reasoning_content`），会兜底取该字段。
- 规则模式（不设 `PERF_AGENT_LLM`）始终可用，DeepSeek 只是可选增强，不改变「输入=实测证据」的防编造约束。
