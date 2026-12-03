from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from typing import Any, Literal

from perf_agent.kernel.manuals import manual_for
from perf_agent.llm.context import build_context
from perf_agent.llm.env import load_dotenv
from perf_agent.llm.schema import SchemaError, parse_and_validate
from perf_agent.models import Branch, Evidence, FactBoard, SuspiciousRange

StepKind = Literal["tool", "draw_conclusion", "ask_human"]

TOOL_NAMES = (
    "compare_wait_present, compare_wait_commands, compare_loading_overlap, "
    "compare_long_frame_wait, compare_runnable, compare_thermal, "
    "compare_cpu_subsystems, compare_hitch_sources, compare_memory_pressure, "
    "compare_gpu_stats, compare_gpu_fill, present_marker_status, compare_present_pipeline, "
    "compare_perf_frames, compare_function_diff, frame_samples, frame_contrast, compare_top_functions, "
    "spot_check_other_sessions, list_signals, query"
)


def _tool_list() -> list[str]:
    return [t.strip() for t in TOOL_NAMES.split(",") if t.strip()]


def _tool_set() -> set[str]:
    return set(_tool_list())


def _prompt_hash(prompt: str) -> str:
    return hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:12]


def _is_unsupported_param(exc: Exception) -> bool:
    """判断异常是否属于「不支持某请求参数」（用于 JSON mode 去参重试）。"""
    msg = str(exc).lower()
    return any(
        k in msg
        for k in ("response_format", "json_object", "invalid_request", "unsupported", "unrecognized")
    )


@dataclass
class PlanStep:
    kind: StepKind
    tool: str | None = None
    args: dict[str, Any] | None = None
    facts: list[dict[str, Any]] | None = None
    hypothesis: str | None = None
    expected_evidence: str | None = None
    conclusion_text: str | None = None
    hop_evidence: list[tuple[str, str]] | None = None  # (label, evidence_id)
    claims_present_wait: bool | None = None  # 结构化声明：结论是否主张"在等呈现/等待 GPU"


def _board_snapshot(board: FactBoard) -> str:
    return json.dumps(
        {
            "confirmed": [f.text for f in board.confirmed],
            "excluded": [f.text for f in board.excluded],
            "pending": [f.text for f in board.pending],
        },
        ensure_ascii=False,
    )


def FactItem_pending(text: str, expected: str):
    from perf_agent.models import FactItem

    return FactItem(text=text, expected_if_true=expected)


def _numbers_seen(evidence: list[Evidence], keys: tuple[str, ...]) -> bool:
    """True when any of these evidence fields carries a non-zero measured value."""
    for ev in evidence:
        for key in keys:
            try:
                if float(ev.numbers.get(key, 0) or 0) > 0:
                    return True
            except (TypeError, ValueError):
                continue
    return False


def _evidence_number(evidence: list[Evidence], key: str) -> float:
    """Latest measured value for a field, 0.0 when absent."""
    for ev in reversed(evidence):
        try:
            val = float(ev.numbers.get(key, 0) or 0)
        except (TypeError, ValueError):
            continue
        if val:
            return val
    return 0.0


class RulePlanner:
    """
    Offline stand-in for the model: follows the loaded branch manual
    (hypotheses → expected evidence → distinguishing query → update board).
    """

    def __init__(self, suspicious: SuspiciousRange):
        self.suspicious = suspicious
        self.manual = manual_for(suspicious.branch)
        self._phase = 0

    def plan(self, board: FactBoard, evidence: list[Evidence]) -> PlanStep:
        evidence_ids = [e.evidence_id for e in evidence]
        if self.suspicious.branch == Branch.GPU:
            return self._plan_gpu(board, evidence_ids, evidence)
        if self.suspicious.branch == Branch.CPU:
            return self._plan_cpu(board, evidence_ids)
        if self.suspicious.branch == Branch.LOADING:
            return self._plan_loading(board, evidence_ids)
        if self.suspicious.branch == Branch.SCHEDULER:
            return self._plan_scheduler(board, evidence_ids)
        return PlanStep(kind="ask_human", conclusion_text="未知分支，移交人工")

    def _plan_gpu(
        self, board: FactBoard, evidence_ids: list[str], evidence: list[Evidence]
    ) -> PlanStep:
        if self._phase == 0:
            self._phase = 1
            board.pending.extend(
                [
                    FactItem_pending(
                        "GPU 受限导致主线程 WaitForPresent",
                        "应看到 wait_present_ratio 相对基线明显升高",
                    ),
                    FactItem_pending(
                        "脚本/逻辑变慢",
                        "应看到超预算帧里业务 C# 方法占比（perf_script_share）升高",
                    ),
                    FactItem_pending(
                        "GC 尖刺",
                        "应看到超预算帧里 GC 占比（perf_gc_share）相对基线升高",
                    ),
                    FactItem_pending(
                        "特效导致带宽/粒子升高",
                        "应看到 gpu_read_bw_during/setpass/particles 高于基线",
                    ),
                ]
            )
            return PlanStep(
                kind="tool",
                tool="compare_wait_present",
                hypothesis="GPU 受限",
                expected_evidence="wait_present_ratio 升高",
            )
        if self._phase == 1:
            self._phase = 2
            return PlanStep(
                kind="tool",
                tool="compare_perf_frames",
                hypothesis="排除脚本/GC",
                expected_evidence="超预算帧业务方法/GC 占比不应主导掉帧",
            )
        if self._phase == 2:
            self._phase = 3
            return PlanStep(
                kind="tool",
                tool="compare_gpu_stats",
                hypothesis="特效导致 GPU 带宽/SetPass/粒子升高",
                expected_evidence="gpu_read_bw_during/setpass/particles 高于基线",
            )
        if self._phase == 3:
            self._phase = 4
            return PlanStep(
                kind="tool",
                tool="spot_check_other_sessions",
                hypothesis="定点验证",
                expected_evidence="其他局 wait_present 方向一致",
            )
        if self._phase == 4:
            self._phase = 5
            return PlanStep(
                kind="tool",
                tool="compare_long_frame_wait",
                hypothesis="长帧里主线程在等什么",
                expected_evidence=(
                    "长帧等待占比高，且等待指向 GPU/呈现"
                    "（WaitForPresent marker 缺失时看唤醒源/阻塞函数）"
                ),
            )
        if self._phase == 5:
            self._phase = 6
            return PlanStep(
                kind="tool",
                tool="compare_present_pipeline",
                hypothesis="区分 pacing / GPU 晚完成 / 队列背压",
                expected_evidence=(
                    "Present 管线三阶段延迟："
                    "GPU completion / PendingRelease / QueuedBuffer"
                ),
            )
        need = ["ev_1", "ev_2", "ev_3", "ev_4"]
        if not all(e in evidence_ids for e in need):
            return PlanStep(kind="ask_human", conclusion_text="证据不齐")
        bw_seen = _numbers_seen(evidence, ("gpu_read_bw_during", "base_gpu_read_bw_during"))
        busy_seen = _numbers_seen(evidence, ("gpu_busy_avg_during", "base_gpu_busy_avg_during"))
        dc_seen = _numbers_seen(evidence, ("dc", "base_dc"))
        if dc_seen:
            gpu_what = "DrawCall/批次显著高于基线（多批次 + 填充压力）"
            hop_label = "DrawCall/批次升高"
        elif bw_seen:
            gpu_what = "GPU 读带宽/SetPass/粒子高于基线"
            hop_label = "GPU 带宽/SetPass/粒子升高"
        elif busy_seen:
            gpu_what = "GPU Busy/SetPass/粒子高于基线（本批无带宽数据）"
            hop_label = "GPU Busy/SetPass/粒子升高"
        else:
            gpu_what = "SetPass/粒子高于基线（本批无 Snapdragon 带宽/Busy 数据）"
            hop_label = "SetPass/粒子升高"
        long_wait_seen = _numbers_seen(evidence, ("long_frame_wait_ratio",))
        perf_measured = _numbers_seen(evidence, ("perf_measured",))
        script_share = _evidence_number(evidence, "perf_script_share")
        gc_share = _evidence_number(evidence, "perf_gc_share")
        symbol_coverage = _evidence_number(evidence, "perf_symbol_coverage")
        script_ms = _evidence_number(evidence, "perf_script_ms")
        if not perf_measured:
            script_tail = "脚本/GC 本批未测量（无逐帧 perf 归因）。"
            script_hop = "脚本/GC 证据（本批未测量）"
        elif symbol_coverage < 0.5:
            script_tail = (
                f"脚本样本占比 {script_share:.0%}（与基线持平，未升高），"
                f"GC 因符号覆盖仅 {symbol_coverage:.0%} 不可判（非排除）。"
            )
            script_hop = "脚本占比持平；GC 符号不足不可判"
        else:
            script_tail = (
                f"符号化实测帧级占比——脚本 {script_share:.0%}、GC {gc_share:.1%}；"
                f"脚本耗时约 {script_ms:.1f} ms（超预算帧时长占比），GC 非主因。"
            )
            script_hop = f"符号化：GC {gc_share:.1%} / 脚本 {script_share:.0%}"
        present_ratio = _evidence_number(evidence, "long_frame_wait_present_ratio")
        gpu_wait_ratio = _evidence_number(evidence, "long_frame_wait_gpu_ratio")
        pipe_measured = _numbers_seen(evidence, ("present_pipeline_measured",))
        pipe_class = ""
        for ev in reversed(evidence):
            if ev.query == "compare_present_pipeline":
                raw = ev.numbers.get("present_pipeline_class")
                pipe_class = str(raw or "").strip()
                break
        pipe_tail = ""
        pipe_hop = ""
        if pipe_measured and pipe_class and pipe_class not in ("unavailable", "0", "0.0"):
            gpu_c = _evidence_number(evidence, "present_gpu_completion_ms")
            pend = _evidence_number(evidence, "present_pending_release_ms")
            queued = _evidence_number(evidence, "present_queued_buffer_ms")
            if pipe_class == "pacing":
                pipe_tail = (
                    f"Present 管线判为 pacing（GPU completion {gpu_c:.1f}ms / "
                    f"PendingRelease {pend:.1f}ms / QueuedBuffer {queued:.1f}ms），"
                    "偏 Swappy/VSync 主动等待而非 GPU 算不动。"
                )
            elif pipe_class == "gpu_bound":
                pipe_tail = (
                    f"Present 管线判为 gpu_bound（GPU completion {gpu_c:.1f}ms），"
                    "GPU 完成偏晚。"
                )
            elif pipe_class == "queue_backpressure":
                pipe_tail = (
                    f"Present 管线判为 queue_backpressure（QueuedBuffer {queued:.1f}ms），"
                    "偏 swapchain/显示队列背压。"
                )
            else:
                pipe_tail = (
                    f"Present 管线 class={pipe_class}"
                    f"（GPU {gpu_c:.1f}ms / Pending {pend:.1f}ms / Queue {queued:.1f}ms）。"
                )
            pipe_hop = f"Present 管线 {pipe_class}"
        gpu_wait_known = _evidence_number(evidence, "long_frame_wait_gpu_known") >= 1.0
        # present_ratio = present/swappy slice 与长帧窗口的重叠率（覆盖），不是等待时间占比。
        if long_wait_seen and present_ratio >= 0.35:
            wait_what = (
                f"长帧内呈现链路（swappy queuePresent / waitUntil）slice 覆盖 "
                f"{present_ratio:.0%}（与长帧窗口重叠率，≠ 主线程等待时间占比），"
                "倾向呈现/帧节奏受限"
            )
            wait_hop = f"呈现链路覆盖长帧 {present_ratio:.0%}"
            if not gpu_wait_known:
                wait_what += "；阻塞函数/唤醒源缺失，等 GPU 唤醒不可判（非排除）"
        elif long_wait_seen and gpu_wait_known and gpu_wait_ratio >= 0.35:
            wait_what = f"长帧里 {gpu_wait_ratio:.0%} 的阻塞指向 GPU/呈现唤醒源"
            wait_hop = "长帧内主线程等待 GPU"
        elif long_wait_seen:
            wait_what = (
                "长帧内主线程大量阻塞，但唤醒源与呈现 marker 均不可用，"
                "暂不能把阻塞归因到 GPU 或锁"
            )
            if not gpu_wait_known:
                wait_what = (
                    "长帧内主线程大量阻塞，但阻塞函数/唤醒源缺失，"
                    "等 GPU/呈现唤醒不可判（不能把 0% 当排除）"
                )
            wait_hop = "长帧内主线程等待占比"
        else:
            wait_what = ""
            wait_hop = ""
        top = "无"
        for ev in reversed(evidence):
            if ev.query == "compare_perf_frames":
                try:
                    diffs = json.loads(ev.numbers.get("perf_top_diff") or "[]")
                    if diffs:
                        top = diffs[0]["name"]
                except (TypeError, ValueError):
                    pass
                break
        if long_wait_seen:
            conclusion = (
                f"该段掉帧：{wait_what}；{gpu_what}，"
                + script_tail
                + (pipe_tail + " " if pipe_tail else "")
                + f"超预算帧相对正常帧热点差分最大的函数={top}。"
                + "其他局定点验证一致。"
            )
            hops = [
                ("呈现管线证据（WaitForPresent marker / swappy 覆盖）", "ev_1"),
                (wait_hop, "ev_5"),
                (hop_label, "ev_3"),
                (script_hop, "ev_2"),
                ("跨局定点验证", "ev_4"),
            ]
            if pipe_hop:
                hops.append((pipe_hop, "ev_6"))
        else:
            conclusion = (
                f"该段掉帧：{gpu_what}；"
                + ("脚本/GC 本批未测量（无逐帧 perf 归因）。" if not perf_measured else "已排除脚本与 GC。")
                + (" " + pipe_tail if pipe_tail else "")
                + f"（没有可用的长帧等待数据，未就主线程等待占比下断言；热点差分最大的函数={top}）"
            )
            hops = [
                ("超预算帧（该段）", "ev_1"),
                (hop_label, "ev_3"),
                ("脚本/GC 证据（本批未测量）" if not perf_measured else "排除脚本/GC", "ev_2"),
                ("跨局定点验证", "ev_4"),
            ]
            if pipe_hop:
                hops.append((pipe_hop, "ev_6"))
        return PlanStep(
            kind="draw_conclusion",
            conclusion_text=conclusion,
            hop_evidence=hops,
        )

    def _plan_cpu(self, board: FactBoard, evidence_ids: list[str]) -> PlanStep:
        if self._phase == 0:
            self._phase = 1
            board.pending.extend(
                [
                    FactItem_pending(
                        "主线程逻辑变慢导致渲染 WaitForCommands",
                        "wait_commands_ratio 相对基线升高",
                    ),
                    FactItem_pending(
                        "其实是 GPU 等待",
                        "wait_present_ratio 应更高；否则排除",
                    ),
                    FactItem_pending(
                        "GC/分配回归",
                        "超预算帧里 perf_gc_share / perf_script_ms 升高",
                    ),
                    FactItem_pending(
                        "新增业务热点符号",
                        "perf_top_diff 出现新的业务 C# 方法",
                    ),
                ]
            )
            return PlanStep(
                kind="tool",
                tool="compare_wait_commands",
                hypothesis="渲染在等主线程",
                expected_evidence="wait_commands_ratio 升高",
            )
        if self._phase == 1:
            self._phase = 2
            return PlanStep(
                kind="tool",
                tool="compare_wait_present",
                hypothesis="排除纯 GPU",
                expected_evidence="WaitPresent 不应比 WaitCommands 更主导",
            )
        if self._phase == 2:
            self._phase = 3
            return PlanStep(
                kind="tool",
                tool="compare_perf_frames",
                hypothesis="GC/脚本回归",
                expected_evidence="超预算帧业务方法或 GC 占比升高",
            )
        if self._phase == 3:
            self._phase = 4
            return PlanStep(
                kind="tool",
                tool="compare_cpu_subsystems",
                hypothesis="物理/动画/UI/网络分项",
                expected_evidence="某一子系统相对基线明显升高",
            )
        if self._phase == 4:
            self._phase = 5
            return PlanStep(
                kind="tool",
                tool="compare_top_functions",
                hypothesis="新增业务符号",
                expected_evidence="top_functions 出现新符号",
            )
        if self._phase == 5:
            self._phase = 6
            return PlanStep(
                kind="tool",
                tool="compare_function_diff",
                hypothesis="按函数身份键找这版变重的函数",
                expected_evidence="同一段内某 C# 方法/引擎符号在超预算帧的占比升高且样本足够",
            )
        need = ["ev_1", "ev_2", "ev_3", "ev_4"]
        if not all(e in evidence_ids for e in need):
            return PlanStep(kind="ask_human", conclusion_text="证据不齐")
        return PlanStep(
            kind="draw_conclusion",
            conclusion_text=(
                "CPU 分支：渲染线程 WaitForCommands / 主线程侧脚本·GC·子系统或热点相对基线恶化；"
                "已对照 WaitPresent 排除纯 GPU；建议结合提交查主线程新增逻辑。"
            ),
            hop_evidence=[
                ("WaitForCommands", "ev_1"),
                ("对照 WaitPresent", "ev_2"),
                ("脚本/GC", "ev_3"),
                ("子系统分项", "ev_4"),
            ],
        )

    def _plan_loading(self, board: FactBoard, evidence_ids: list[str]) -> PlanStep:
        if self._phase == 0:
            self._phase = 1
            board.pending.extend(
                [
                    FactItem_pending(
                        "同步加载撞进战斗段",
                        "loading_overlap_ratio 相对基线升高",
                    ),
                    FactItem_pending(
                        "Shader/资源上传尖峰",
                        "top_functions 含加载/编译符号",
                    ),
                    FactItem_pending(
                        "误判为 GPU/CPU 逻辑回归",
                        "WaitPresent/WaitCommands 不应更主导",
                    ),
                ]
            )
            return PlanStep(
                kind="tool",
                tool="compare_loading_overlap",
                hypothesis="长帧与加载重叠",
                expected_evidence="loading_overlap_ratio 升高",
            )
        if self._phase == 1:
            self._phase = 2
            return PlanStep(
                kind="tool",
                tool="compare_hitch_sources",
                hypothesis="编译/IO/分配尖峰",
                expected_evidence="shader_compile 或 io_wait 或 alloc 尖峰升高",
            )
        if self._phase == 2:
            self._phase = 3
            return PlanStep(
                kind="tool",
                tool="compare_top_functions",
                hypothesis="加载/编译符号",
                expected_evidence="热点含 Loading/ReadObject/Shader 等",
            )
        if self._phase == 3:
            self._phase = 4
            return PlanStep(
                kind="tool",
                tool="compare_wait_present",
                hypothesis="排除纯 GPU",
                expected_evidence="WaitPresent 不应单独解释",
            )
        need = ["ev_1", "ev_2", "ev_3"]
        if not all(e in evidence_ids for e in need):
            return PlanStep(kind="ask_human", conclusion_text="证据不齐")
        return PlanStep(
            kind="draw_conclusion",
            conclusion_text=(
                "Loading 分支：超预算长帧与加载/编译/IO 类尖峰相关；"
                "建议预热 shader、预加载或对象池，并拆分加载段与战斗段窗口。"
            ),
            hop_evidence=[
                ("加载重叠比", "ev_1"),
                ("编译/IO/分配", "ev_2"),
                ("加载相关热点", "ev_3"),
            ],
        )

    def _plan_scheduler(self, board: FactBoard, evidence_ids: list[str]) -> PlanStep:
        if self._phase == 0:
            self._phase = 1
            board.pending.extend(
                [
                    FactItem_pending(
                        "关键线程 Runnable 排队",
                        "runnable_ratio 相对基线升高",
                    ),
                    FactItem_pending(
                        "热降频/限频",
                        "thermal 标记或频率下降与掉帧对齐",
                    ),
                    FactItem_pending(
                        "其实是 GPU/CPU/Loading",
                        "对应 wait/重叠信号应更强；否则排除",
                    ),
                ]
            )
            return PlanStep(
                kind="tool",
                tool="compare_runnable",
                hypothesis="调度排队",
                expected_evidence="runnable_ratio 升高",
            )
        if self._phase == 1:
            self._phase = 2
            return PlanStep(
                kind="tool",
                tool="compare_wait_present",
                hypothesis="排除 GPU",
                expected_evidence="WaitPresent 不强",
            )
        if self._phase == 2:
            self._phase = 3
            return PlanStep(
                kind="tool",
                tool="compare_wait_commands",
                hypothesis="排除 CPU wait",
                expected_evidence="WaitCommands 不强",
            )
        if self._phase == 3:
            self._phase = 4
            return PlanStep(
                kind="tool",
                tool="compare_loading_overlap",
                hypothesis="排除 Loading",
                expected_evidence="loading_overlap 不强",
            )
        if self._phase == 4:
            self._phase = 5
            return PlanStep(
                kind="tool",
                tool="compare_memory_pressure",
                hypothesis="内存压力",
                expected_evidence="memory_pressure 是否升高",
            )
        if self._phase == 5:
            self._phase = 6
            return PlanStep(
                kind="tool",
                tool="compare_thermal",
                hypothesis="温度佐证/热墙",
                expected_evidence="窗口峰值温度或 Thermal Status 升高、或已有热降频标记",
            )
        need = ["ev_1"]
        if not all(e in evidence_ids for e in need):
            return PlanStep(kind="ask_human", conclusion_text="证据不齐")
        return PlanStep(
            kind="draw_conclusion",
            conclusion_text=(
                "Scheduler 分支：热/降频、Runnable 抢核或内存压力等系统因素更可疑；"
                "已排除或弱化 WaitPresent/Commands/Loading 作为主因；优先控环境重测。"
            ),
            hop_evidence=[
                ("Runnable/频率/热", "ev_1"),
                ("排除 WaitPresent", "ev_2"),
                ("排除 WaitCommands", "ev_3"),
                ("排除 Loading", "ev_4"),
                ("温度佐证（thermal）", "ev_6"),
            ],
        )


class LlmPlanner:
    """
    Optional thin adapter. Requires OPENAI_API_KEY or ANTHROPIC_API_KEY.
    Falls back to RulePlanner if call fails or package missing.
    """

    def __init__(
        self,
        suspicious: SuspiciousRange,
        fallback: RulePlanner,
        runlog: Any | None = None,
    ):
        self.suspicious = suspicious
        self.fallback = fallback
        self.manual = manual_for(suspicious.branch)
        self.provider = os.environ.get("PERF_AGENT_LLM", "").lower()
        self.runlog = runlog

    # checkpoint 续跑读写 planner._phase；代理到 RulePlanner，避免外层永远是 0。
    @property
    def _phase(self) -> int:
        return int(getattr(self.fallback, "_phase", 0))

    @_phase.setter
    def _phase(self, value: int) -> None:
        self.fallback._phase = int(value)

    def plan(self, board: FactBoard, evidence: list[Evidence]) -> PlanStep:
        evidence_ids = [e.evidence_id for e in evidence]
        if self.provider not in {"openai", "anthropic", "deepseek", "ollama", "local"}:
            return self.fallback.plan(board, evidence)
        prompt = (
            "你是游戏性能下钻 Agent。每轮：列出可能原因、写预期证据、选最能区分的查询。"
            "只能输出 JSON："
            '{"kind":"tool|draw_conclusion|ask_human","tool":"...","hypothesis":"...",'
            '"expected_evidence":"...","conclusion_text":"..."}。\n'
            f"手册:\n{self.manual}\n"
            f"可疑区间: {self.suspicious}\n"
            f"事实板: {_board_snapshot(board)}\n"
            f"已有证据: {evidence_ids}\n"
            f"可用工具: {TOOL_NAMES}\n"
        )
        prompt = build_context(
            self.suspicious, self.manual, board, evidence, _tool_list()
        )
        try:
            text = self._complete(prompt)
            data = parse_and_validate(text, _tool_set())
            hops = data.get("hop_evidence") or []
            if self.runlog is not None:
                self.runlog.llm(_prompt_hash(prompt), ok=True, raw=text)
            return PlanStep(
                kind=data["kind"],
                tool=data.get("tool"),
                args=data.get("args") or None,
                facts=data.get("facts") or None,
                hypothesis=data.get("hypothesis"),
                expected_evidence=data.get("expected_evidence"),
                conclusion_text=data.get("conclusion_text"),
                hop_evidence=[(str(label), str(eid)) for label, eid in hops] or None,
                claims_present_wait=data.get("claims_present_wait"),
            )
        except (SchemaError, ValueError) as exc:
            if self.runlog is not None:
                self.runlog.llm(_prompt_hash(prompt), ok=False, raw="", error=str(exc))
            return self.fallback.plan(board, evidence)
        except Exception as exc:  # provider / network failure
            if self.runlog is not None:
                self.runlog.llm(_prompt_hash(prompt), ok=False, raw="", error=str(exc))
            return self.fallback.plan(board, evidence)

    def _complete(self, prompt: str) -> str:
        if self.provider == "openai":
            from openai import OpenAI

            client = OpenAI()
            r = client.chat.completions.create(
                model=os.environ.get("PERF_AGENT_MODEL", "gpt-4o-mini"),
                messages=[{"role": "user", "content": prompt}],
                temperature=0,
            )
            return r.choices[0].message.content or "{}"
        if self.provider == "deepseek":
            # DeepSeek 走 OpenAI 兼容接口；key / base_url / model 全部可用环境变量覆盖。
            from openai import OpenAI

            client = OpenAI(
                api_key=os.environ.get("DEEPSEEK_API_KEY", ""),
                base_url=os.environ.get(
                    "PERF_AGENT_DEEPSEEK_BASE_URL", "https://api.deepseek.com"
                ),
            )
            kwargs: dict[str, Any] = {
                "model": os.environ.get("PERF_AGENT_MODEL", "deepseek-chat"),
                "messages": [
                    {"role": "system", "content": "你是游戏性能下钻 Agent，只输出 JSON。"},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0,
                "stream": False,
            }
            if os.environ.get("PERF_AGENT_DEEPSEEK_THINKING", "1") != "0":
                kwargs["reasoning_effort"] = os.environ.get(
                    "PERF_AGENT_REASONING_EFFORT", "high"
                )
                kwargs["extra_body"] = {"thinking": {"type": "enabled"}}
            # 非推理模型默认用 JSON mode 提升结构化输出成功率；不支持时自动去掉重试一次。
            if os.environ.get("PERF_AGENT_DEEPSEEK_JSON_MODE", "1") != "0" and "extra_body" not in kwargs:
                kwargs["response_format"] = {"type": "json_object"}
            try:
                r = client.chat.completions.create(**kwargs)
            except Exception as exc:  # noqa: BLE001
                if "response_format" in kwargs and _is_unsupported_param(exc):
                    kwargs.pop("response_format")
                    r = client.chat.completions.create(**kwargs)
                else:
                    raise
            msg = r.choices[0].message
            content = msg.content or ""
            if not content.strip():
                content = getattr(msg, "reasoning_content", "") or ""
            return content or "{}"
        if self.provider == "anthropic":
            import anthropic

            client = anthropic.Anthropic()
            r = client.messages.create(
                model=os.environ.get("PERF_AGENT_MODEL", "claude-sonnet-4-20250514"),
                max_tokens=800,
                messages=[{"role": "user", "content": prompt}],
            )
            return r.content[0].text
        if self.provider in {"ollama", "local"}:
            # Local, free, no API key. Talks to an Ollama server over stdlib HTTP.
            import json as _json
            import urllib.request as _ur

            host = os.environ.get("PERF_AGENT_OLLAMA_HOST", "http://localhost:11434").rstrip("/")
            model = os.environ.get("PERF_AGENT_MODEL", "qwen2.5:7b")
            payload = _json.dumps(
                {
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "stream": False,
                    "format": "json",  # force a single JSON object
                    "options": {"temperature": 0, "num_ctx": 8192},
                }
            ).encode("utf-8")
            req = _ur.Request(
                f"{host}/api/chat",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            with _ur.urlopen(req, timeout=120) as resp:
                data = _json.loads(resp.read().decode("utf-8"))
            msg = data.get("message") or {}
            content = msg.get("content") or ""
            # Some reasoning models (e.g. DeepSeek-R1) put CoT in 'thinking';
            # fall back to it only if the answer channel is empty.
            if not content.strip():
                content = msg.get("thinking") or ""
            return content or "{}"
        return "{}"


def make_planner(suspicious: SuspiciousRange, *, runlog: Any | None = None):
    load_dotenv()
    rule = RulePlanner(suspicious)
    if os.environ.get("PERF_AGENT_LLM"):
        return LlmPlanner(suspicious, fallback=rule, runlog=runlog)
    return rule
