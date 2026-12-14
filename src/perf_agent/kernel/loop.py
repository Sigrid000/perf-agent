from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

from perf_agent.guard.sandbox import ReadOnlySandbox, SandboxViolation
from perf_agent.kernel.planner import PlanStep, make_planner
from perf_agent.kernel.tools import ReadOnlyToolkit
from perf_agent.models import (
    Branch,
    CausalChain,
    CausalHop,
    Evidence,
    FactBoard,
    FactItem,
    KernelResult,
    SessionMetrics,
    SuspiciousRange,
)


def _num(ev, key: str, default: float = 0.0) -> float:
    try:
        return float(ev.numbers.get(key, default) or 0.0)
    except (TypeError, ValueError):
        return default


def _gpu_stats_supported(ev) -> tuple[bool, str]:
    """Whether compare_gpu_stats numbers show a real (non-degenerate) GPU-side rise."""
    base_bw = _num(ev, "base_gpu_read_bw_during"); cur_bw = _num(ev, "gpu_read_bw_during")
    base_busy = _num(ev, "base_gpu_busy_avg_during"); cur_busy = _num(ev, "gpu_busy_avg_during")
    base_p = _num(ev, "base_particles"); cur_p = _num(ev, "particles")
    base_sp = _num(ev, "base_setpass"); cur_sp = _num(ev, "setpass")
    base_dc = _num(ev, "base_dc"); cur_dc = _num(ev, "dc")
    bw_up = (base_bw > 0 or cur_bw > 0) and cur_bw > base_bw * 1.2
    # 缺 utilization 时 busy 只是估算，不能当主信号。
    busy_ok = _num(ev, "gpu_busy_assertable", 1.0) >= 1.0
    if "utilization" in str(ev.numbers.get("gpu_fill_missing") or "").lower():
        busy_ok = False
    busy_up = (
        busy_ok
        and (base_busy > 0 or cur_busy > 0)
        and cur_busy >= 85
        and cur_busy >= base_busy + 10
    )
    p_up = cur_p >= max(base_p * 1.5, base_p + 500)
    sp_up = cur_sp >= max(base_sp * 1.5, base_sp + 50)
    dc_up = base_dc > 0 and cur_dc >= max(base_dc * 1.5, base_dc + 100)
    if bw_up or busy_up or p_up or sp_up or dc_up:
        return True, "ok"
    return False, "GPU 粒子/SetPass/DrawCall/Busy/带宽均未显示可支撑的升高"


def _evidence_supports_claim(ev) -> tuple[bool, str]:
    """Whether this evidence's measured numbers positively support the metric it reports.
    Thresholds mirror the board-update logic so 'support' means the same thing the board confirms."""
    q = ev.query
    if q == "compare_wait_present":
        r = _num(ev, "wait_present_ratio")
        return (True, "ok") if r >= 0.35 else (False, f"WaitForPresent 仅 {r:.2f}（阈值 0.35）")
    if q == "compare_wait_commands":
        r = _num(ev, "wait_commands_ratio")
        return (True, "ok") if r >= 0.25 else (False, f"WaitForCommands 仅 {r:.2f}（阈值 0.25）")
    if q == "compare_loading_overlap":
        r = _num(ev, "loading_overlap_ratio")
        return (True, "ok") if r >= 0.20 else (False, f"加载重叠比仅 {r:.2f}（阈值 0.20）")
    if q == "compare_long_frame_wait":
        r = _num(ev, "long_frame_wait_ratio")
        gpu_wait = _num(ev, "long_frame_wait_gpu_ratio")
        present = _num(ev, "long_frame_wait_present_ratio")
        if r >= 0.45 and (gpu_wait >= 0.35 or present >= 0.50):
            return True, "ok"
        return False, (
            f"长帧等待 {r:.2f}／等 GPU {gpu_wait:.2f}／呈现链路 {present:.2f}"
            "（需 ≥0.45 且 [GPU 等待 ≥0.35 或 呈现链路 ≥0.50]）"
        )
    if q == "compare_runnable":
        r = _num(ev, "runnable_ratio"); thr = _num(ev, "thermal_throttled") >= 1.0
        return (True, "ok") if (r >= 0.30 or thr) else (False, f"Runnable 仅 {r:.2f} 且无热降频标记")
    if q == "compare_thermal":
        peak = _num(ev, "thermal_peak_c"); thr = _num(ev, "thermal_throttled") >= 1.0
        return (True, "ok") if (peak >= 45.0 or thr) else (
            False, f"窗口峰值温度仅 {peak:.1f}°C 且无热降频标记"
        )
    if q == "compare_perf_frames":
        if _num(ev, "perf_measured") < 1.0:
            return False, "本批没有逐帧 perf 归因（无 perf.data/符号/时钟不可换算）"
        script_up = _num(ev, "perf_script_share") > _num(ev, "base_perf_script_share") + 0.10
        gc_up = _num(ev, "perf_gc_share") > _num(ev, "base_perf_gc_share") + 0.05
        return (True, "ok") if (script_up or gc_up) else (False, "超预算帧的业务方法/GC 占比未显示升高")
    if q == "compare_cpu_subsystems":
        for ck, bk in (
            ("physics_ms", "base_physics_ms"), ("anim_ms", "base_anim_ms"),
            ("ui_rebuild_ms", "base_ui_rebuild_ms"), ("net_ms", "base_net_ms"),
        ):
            if _num(ev, ck) > max(0.3, _num(ev, bk) * 1.5):
                return True, "ok"
        return False, "物理/动画/UI/网络分项无明显抬升"
    if q == "compare_hitch_sources":
        if _num(ev, "shader_compile_ratio") >= _num(ev, "base_shader_compile_ratio") + 0.03:
            return True, "ok"
        if _num(ev, "io_wait_ratio") >= _num(ev, "base_io_wait_ratio") + 0.05:
            return True, "ok"
        if _num(ev, "alloc_kb_frame") >= _num(ev, "base_alloc_kb_frame") + 64:
            return True, "ok"
        return False, "编译/IO/分配尖峰不明显"
    if q == "compare_memory_pressure":
        r = _num(ev, "memory_pressure")
        return (True, "ok") if r >= 0.7 else (False, f"内存压力仅 {r:.2f}")
    if q == "compare_gpu_fill":
        scale = _num(ev, "shader_scale")
        work = _num(ev, "work_scale")
        return (True, "ok") if (scale >= 1.3 or work >= 1.3) else (
            False, "填充/着色工作量倍率不明显"
        )
    if q == "compare_gpu_stats":
        return _gpu_stats_supported(ev)
    if q == "compare_present_pipeline":
        if _num(ev, "present_pipeline_measured") < 1.0:
            return False, "Present 管线 counter 未测量"
        cls = str(ev.numbers.get("present_pipeline_class") or "").strip()
        if cls in ("pacing", "gpu_bound", "queue_backpressure", "mixed"):
            return True, "ok"
        return False, f"Present 管线 class={cls or 'empty'}"
    if q == "spot_check_other_sessions":
        r = _num(ev, "spot_consistent")
        return (True, "ok") if r >= 1.0 else (False, "其他局定点验证不一致")
    return True, "ok"


def _claims_present_wait(step: PlanStep) -> bool:
    # 首选 LLM 的结构化声明，避免从自然语言里猜（"WaitForPresent 缺失"这类否定句易误判）。
    if step.claims_present_wait is not None:
        return step.claims_present_wait
    blob = ((step.conclusion_text or "") + " " + " ".join(
        l for l, _ in (step.hop_evidence or [])
    )).lower()
    if any(n in blob for n in ("而非空等", "非空等", "不是等待", "非等待", "不可据此", "不能据此", "无法判定", "不可定量", "marker 缺失", "无法用", "不能据此判定", "无法定量", "排除纯 gpu", "排除纯gpu", "已对照 waitpresent", "对照 waitpresent", "未主张等待", "不主张等待")):
        return False
    return any(
        k in blob
        for k in ("waitforpresent", "wait_present", "wait present", "等待 gpu", "等待gpu", "gpu 等待")
    )


def _branch_primary_supported(branch: Branch, evidence) -> bool:
    """At least one of the branch's decisive signals must be backed by real data."""
    for ev in evidence:
        q = ev.query
        if branch == Branch.GPU:
            if q == "compare_wait_present" and _num(ev, "wait_present_ratio") >= 0.35:
                return True
            if q == "compare_gpu_stats" and _gpu_stats_supported(ev)[0]:
                return True
            if q == "compare_gpu_fill" and _evidence_supports_claim(ev)[0]:
                return True
            if q == "compare_long_frame_wait" and _evidence_supports_claim(ev)[0]:
                return True
        elif branch == Branch.CPU:
            if q in (
                "compare_wait_commands", "compare_runnable",
                "compare_perf_frames", "compare_cpu_subsystems",
            ) and _evidence_supports_claim(ev)[0]:
                return True
            if q == "compare_top_functions":
                return True
            if q == "frame_samples" and _num(ev, "perf_measured") >= 1.0:
                return True
        elif branch == Branch.LOADING:
            if q in ("compare_loading_overlap", "compare_hitch_sources") and _evidence_supports_claim(ev)[0]:
                return True
            if q == "compare_top_functions":
                return True
        elif branch == Branch.SCHEDULER:
            if q == "compare_runnable" and (
                _num(ev, "runnable_ratio") >= 0.30
                or _num(ev, "thermal_throttled") >= 1.0
                or _num(ev, "cpu_freq_ratio") < 0.85
            ):
                return True
            if q == "compare_memory_pressure" and _num(ev, "memory_pressure") >= 0.7:
                return True
            if q == "compare_thermal" and _evidence_supports_claim(ev)[0]:
                return True
    return False


def _validate_conclusion(
    step: PlanStep, toolkit: ReadOnlyToolkit, board: FactBoard, branch: Branch
) -> tuple[bool, str]:
    """code_validation + evidence-sufficiency gate.

    Rejects a conclusion when it is unsupported by the measured numbers — e.g. claiming
    'main thread waiting on GPU' while wait_present_ratio is ~0 (missing or absent), or
    concluding a branch whose primary signal shows no real rise. Prevents concluding on
    zero/missing data or on self-contradictory evidence.
    """
    if not step.hop_evidence:
        return False, "缺少因果链 hops"
    by_id = {e.evidence_id: e for e in toolkit.evidence}
    for label, eid in step.hop_evidence:
        if eid not in by_id:
            return False, f"证据不存在: {eid} ({label})"

    # (1) No self-contradiction: cannot claim 'waiting on GPU / WaitForPresent' while the
    #     WaitForPresent evidence is ~0 (i.e. not measured or genuinely zero).
    if _claims_present_wait(step):
        present_evs = [
            by_id[eid] for _, eid in step.hop_evidence
            if by_id[eid].query == "compare_wait_present"
        ] or [e for e in toolkit.evidence if e.query == "compare_wait_present"]
        ratio = max((_num(e, "wait_present_ratio") for e in present_evs), default=0.0)
        if ratio < 0.35:
            # Release 包常常没有 Gfx.WaitForPresent marker；此时允许用「长帧内主线程
            # 等待占比 + GPU/呈现侧唤醒」作为等价证据。
            gpu_wait = max(
                (_num(e, "long_frame_wait_gpu_ratio") for e in toolkit.evidence), default=0.0
            )
            long_wait = max(
                (_num(e, "long_frame_wait_ratio") for e in toolkit.evidence), default=0.0
            )
            # swappy（Android Frame Pacing）的 queuePresent/waitUntil 是 release 包里
            # 仍在的呈现链路证据，可直接支撑「等待呈现」这一跳。
            present_long = max(
                (_num(e, "long_frame_wait_present_ratio") for e in toolkit.evidence),
                default=0.0,
            )
            if not (present_long >= 0.35 or (gpu_wait >= 0.35 and long_wait >= 0.45)):
                # 或者：draw call 相对基线翻倍 + 长帧主要耗在主线程等待上（overdraw 类内容回归）。
                dc_up = any(
                    _num(e, "base_dc") > 0
                    and _num(e, "dc")
                    >= max(_num(e, "base_dc") * 1.5, _num(e, "base_dc") + 100)
                    for e in toolkit.evidence
                )
                if not (dc_up and long_wait >= 0.45):
                    return False, (
                        f"自相矛盾：结论声称等待 GPU/Present，但 wait_present_ratio={ratio:.2f}，"
                        f"长帧等待 {long_wait:.2f}／其中等 GPU/呈现 {gpu_wait:.2f}，"
                        f"draw call 翻倍={dc_up}"
                        "（未测到或为 0，证据不支持该因果）"
                    )

    # (2) The branch's primary signal must actually be supported by the evidence.
    if not _branch_primary_supported(branch, toolkit.evidence):
        return False, f"证据不足：{branch.value} 分支的主信号未被数据支持，拒绝下结论"

    return True, "ok"


def _render_placeholders(text: str, evidence: list[Evidence]) -> str:
    """把 {{ev_3.base_p95_ms}} 这类占位符替换成证据库里的真实数字。"""
    by_id = {e.evidence_id: e for e in evidence}

    def repl(m: re.Match[str]) -> str:
        ref = m.group(1)
        if "." in ref:
            eid, key = ref.split(".", 1)
            ev = by_id.get(eid)
            if ev is not None:
                return str(ev.numbers.get(key, ""))
        return m.group(0)

    return re.sub(r"\{\{([^}]+)\}\}", repl, text or "")


def _latest_spot_check(evidence: list[Evidence]) -> Evidence | None:
    for ev in reversed(evidence):
        if ev.query == "spot_check_other_sessions":
            return ev
    return None


def _spot_check_blocks_conclusion(evidence: list[Evidence]) -> tuple[bool, str]:
    """定点验证未通过时挡结论；跳过（无其他局）或一致则放行。"""
    ev = _latest_spot_check(evidence)
    if ev is None:
        return True, "缺少定点验证证据"
    if _num(ev, "spot_skipped") >= 1.0:
        return False, "ok"
    if _num(ev, "spot_consistent") >= 1.0:
        return False, "ok"
    return True, "定点验证未通过：其他局同向信号不一致，不能只凭这一对下结论"


def _ensure_spot_check(
    sandbox: ReadOnlySandbox,
    toolkit: ReadOnlyToolkit,
    board: FactBoard,
    *,
    store: Any | None,
    runlog: Any | None,
) -> Evidence:
    """结论前强制跑定点验证：规划器/模型没调也由代码补上。"""
    existing = _latest_spot_check(toolkit.evidence)
    if existing is not None:
        return existing
    step = PlanStep(
        kind="tool",
        tool="spot_check_other_sessions",
        hypothesis="定点验证（代码强制）",
        expected_evidence="其他可用局同向信号一致，或无其他局可跳过",
    )
    ev = sandbox.dispatch("spot_check_other_sessions")
    if store is not None:
        store.append(ev)
    if runlog is not None:
        runlog.tool("spot_check_other_sessions", ev.evidence_id, ev.summary)
        runlog.event("spot_check_forced", evidence_id=ev.evidence_id)
    _update_board_from_evidence(board, step, ev)
    return ev


def _checkpoint_path(checkpoint_dir: Path, round_i: int) -> Path:
    return checkpoint_dir / f"round_{round_i:03d}.json"


def _fact_to_ckpt(f: FactItem) -> dict[str, Any]:
    return {
        "text": f.text,
        "evidence_ids": list(f.evidence_ids or []),
        "expected_if_true": f.expected_if_true,
    }


def _fact_from_ckpt(raw: Any) -> FactItem:
    # 兼容旧 checkpoint：board 项曾是纯字符串。
    if isinstance(raw, str):
        return FactItem(text=raw)
    if isinstance(raw, dict):
        return FactItem(
            text=str(raw.get("text", "")),
            evidence_ids=[str(x) for x in (raw.get("evidence_ids") or [])],
            expected_if_true=raw.get("expected_if_true"),
        )
    return FactItem(text=str(raw))


def _save_checkpoint(
    checkpoint_dir: Path,
    round_i: int,
    board: FactBoard,
    evidence: list[Evidence],
    phase: int,
    suspicious: SuspiciousRange,
    *,
    status: str = "running",
    message: str = "",
    chain: CausalChain | None = None,
) -> None:
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "round": round_i,
        "phase": phase,
        "status": status,
        "message": message,
        "board": {
            "confirmed": [_fact_to_ckpt(f) for f in board.confirmed],
            "excluded": [_fact_to_ckpt(f) for f in board.excluded],
            "pending": [_fact_to_ckpt(f) for f in board.pending],
        },
        "evidence": [
            {
                "evidence_id": e.evidence_id,
                "query": e.query,
                "trace_hash": e.trace_hash,
                "summary": e.summary,
                "numbers": e.numbers,
            }
            for e in evidence
        ],
        "suspicious": {
            "device": suspicious.device,
            "scene_segment": suspicious.scene_segment,
            "pair_id": suspicious.pair_id,
            "branch": suspicious.branch.value,
            "baseline_session": suspicious.baseline_session,
            "current_session": suspicious.current_session,
        },
    }
    if chain is not None:
        payload["chain"] = {
            "conclusion": chain.conclusion,
            "hops": [{"label": h.label, "evidence_id": h.evidence_id} for h in chain.hops],
        }
    path = _checkpoint_path(checkpoint_dir, round_i)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_latest_checkpoint(checkpoint_dir: Path) -> Optional[dict[str, Any]]:
    if not checkpoint_dir.exists():
        return None
    files = sorted(checkpoint_dir.glob("round_*.json"))
    if not files:
        return None
    return json.loads(files[-1].read_text(encoding="utf-8"))


def _restore_board(payload: dict[str, Any]) -> FactBoard:
    board = FactBoard()
    b = payload.get("board", {})
    board.confirmed = [_fact_from_ckpt(t) for t in b.get("confirmed", [])]
    board.excluded = [_fact_from_ckpt(t) for t in b.get("excluded", [])]
    board.pending = [_fact_from_ckpt(t) for t in b.get("pending", [])]
    return board


def _restore_chain(payload: dict[str, Any]) -> CausalChain | None:
    raw = payload.get("chain")
    if not isinstance(raw, dict):
        return None
    hops = [
        CausalHop(label=str(h.get("label", "")), evidence_id=str(h.get("evidence_id", "")))
        for h in (raw.get("hops") or [])
        if isinstance(h, dict)
    ]
    return CausalChain(hops=hops, conclusion=str(raw.get("conclusion") or ""))


def _restore_evidence(payload: dict[str, Any]) -> list[Evidence]:
    out: list[Evidence] = []
    for item in payload.get("evidence", []):
        out.append(
            Evidence(
                evidence_id=item["evidence_id"],
                query=item["query"],
                trace_hash=item.get("trace_hash", ""),
                summary=item.get("summary", ""),
                numbers=item.get("numbers", {}),
            )
        )
    return out


def run_kernel(
    sessions: list[SessionMetrics],
    suspicious: SuspiciousRange,
    *,
    max_rounds: int = 8,
    runlog: Any | None = None,
    store: Any | None = None,
    checkpoint_dir: str | Path | None = None,
) -> KernelResult:
    """
    Doc kernel loop:
      budget → plan → conclude(validate) | ask_human | tool → 更新事实板 → no_progress?
    新增：checkpoint 续跑。每轮结束落盘；崩溃重启时读取最新 round 续跑。
    """
    traces = {s.session_id: Path(s.trace_path) for s in sessions if s.trace_path}
    toolkit = ReadOnlyToolkit(sessions, suspicious, traces=traces)
    sandbox = ReadOnlySandbox(toolkit)
    planner = make_planner(suspicious, runlog=runlog)

    ckpt_dir = Path(checkpoint_dir) if checkpoint_dir else None
    start_round = 1
    board = FactBoard()
    prev = FactBoard()
    stagnant = 0

    # ── 续跑：读取最新 checkpoint ──
    if ckpt_dir is not None:
        latest = _load_latest_checkpoint(ckpt_dir)
        if latest is not None:
            board = _restore_board(latest)
            restored_evidence = _restore_evidence(latest)
            toolkit.evidence = restored_evidence
            if hasattr(planner, "_phase"):
                planner._phase = int(latest.get("phase", 1))
            terminal = str(latest.get("status") or "")
            # 已结束的方向禁止再 resume 空转（曾把 concluded 续成 unfinished）。
            if terminal in {"concluded", "handoff", "unfinished"}:
                if runlog is not None:
                    runlog.event(
                        "checkpoint_reuse_terminal",
                        round=int(latest.get("round", 0)),
                        status=terminal,
                    )
                return KernelResult(
                    status=terminal,  # type: ignore[arg-type]
                    fact_board=board,
                    evidence=toolkit.evidence,
                    chain=_restore_chain(latest),
                    message=str(latest.get("message") or terminal),
                    rounds=int(latest.get("round", 0)),
                )
            start_round = int(latest.get("round", 1)) + 1
            if runlog is not None:
                runlog.event("checkpoint_resumed", round=start_round - 1)
            prev = FactBoard(
                confirmed=list(board.confirmed),
                excluded=list(board.excluded),
                pending=list(board.pending),
            )

    for round_i in range(start_round, max_rounds + 1):
        step = planner.plan(board, toolkit.evidence)
        if runlog is not None:
            runlog.plan(step.kind, step.tool, round=round_i)

        if step.kind == "ask_human":
            msg = step.conclusion_text or "需要人工"
            if ckpt_dir is not None:
                _save_checkpoint(
                    ckpt_dir, round_i, board, toolkit.evidence,
                    getattr(planner, "_phase", 0), suspicious,
                    status="handoff", message=msg,
                )
            return KernelResult(
                status="handoff",
                fact_board=board,
                evidence=toolkit.evidence,
                message=msg,
                rounds=round_i,
            )

        if step.kind == "draw_conclusion":
            # 定点验证：结论前由代码强制执行（规划器/LLM 没调也会补跑）。
            # 有其他局且方向不一致 → 拒收结论，继续挖或交给停滞交人；无其他局则跳过。
            try:
                _ensure_spot_check(
                    sandbox, toolkit, board, store=store, runlog=runlog
                )
            except SandboxViolation as exc:
                if runlog is not None:
                    runlog.event("sandbox_blocked", tool="spot_check_other_sessions", error=str(exc))
                raise

            ok, reason = _validate_conclusion(step, toolkit, board, suspicious.branch)
            if not ok or len(board.excluded) < 1:
                reason = reason if not ok else "未排除竞争假设"
                board.pending.append(
                    FactItem(
                        text=f"结论被拒（证据充分性校验）: {reason}",
                        expected_if_true="补充可支撑该结论的证据（WaitForPresent / GPU Busy / simpleperf 栈等）",
                    )
                )
                msg = f"未下结论：{reason}"
                if ckpt_dir is not None:
                    _save_checkpoint(
                        ckpt_dir, round_i, board, toolkit.evidence,
                        getattr(planner, "_phase", 0), suspicious,
                        status="handoff", message=msg,
                    )
                return KernelResult(
                    status="handoff",
                    fact_board=board,
                    evidence=toolkit.evidence,
                    message=msg,
                    rounds=round_i,
                )

            blocked, spot_reason = _spot_check_blocks_conclusion(toolkit.evidence)
            if blocked:
                board.pending.append(
                    FactItem(
                        text=f"结论被拒（定点验证）: {spot_reason}",
                        expected_if_true="其他局同向再现，或排除偶发后重测",
                    )
                )
                stagnant += 1
                if ckpt_dir is not None:
                    _save_checkpoint(
                        ckpt_dir, round_i, board, toolkit.evidence,
                        getattr(planner, "_phase", 0), suspicious,
                    )
                if runlog is not None:
                    runlog.event(
                        "spot_check_rejected",
                        reason=spot_reason,
                        stagnant=stagnant,
                        round=round_i,
                    )
                # 规则规划器往往会立刻再下结论；两轮定点不过就交人，避免空转。
                if stagnant >= 2:
                    msg = f"未下结论：{spot_reason}"
                    if ckpt_dir is not None:
                        _save_checkpoint(
                            ckpt_dir, round_i, board, toolkit.evidence,
                            getattr(planner, "_phase", 0), suspicious,
                            status="handoff", message=msg,
                        )
                    return KernelResult(
                        status="handoff",
                        fact_board=board,
                        evidence=toolkit.evidence,
                        message=msg,
                        rounds=round_i,
                    )
                continue

            # 占位符渲染：{{ev_3.base_p95_ms}} → 真实数字，避免模型抄错/幻觉
            conclusion_text = _render_placeholders(
                step.conclusion_text or "", toolkit.evidence
            )
            chain = CausalChain(
                hops=[CausalHop(label=l, evidence_id=e) for l, e in (step.hop_evidence or [])],
                conclusion=conclusion_text,
            )
            spot_ev = _latest_spot_check(toolkit.evidence)
            if spot_ev is not None and _num(spot_ev, "spot_skipped") < 1.0:
                # 有其他局且已通过：把定点验证挂进因果链，报告可追溯。
                if not any(eid == spot_ev.evidence_id for _, eid in (step.hop_evidence or [])):
                    chain.hops.append(
                        CausalHop(label="跨局定点验证", evidence_id=spot_ev.evidence_id)
                    )
            board.confirmed.append(
                FactItem(
                    text=chain.conclusion,
                    evidence_ids=[h.evidence_id for h in chain.hops],
                )
            )
            if ckpt_dir is not None:
                _save_checkpoint(
                    ckpt_dir, round_i, board, toolkit.evidence,
                    getattr(planner, "_phase", 0), suspicious,
                    status="concluded", message=chain.conclusion, chain=chain,
                )
            return KernelResult(
                status="concluded",
                fact_board=board,
                evidence=toolkit.evidence,
                chain=chain,
                message=chain.conclusion,
                rounds=round_i,
            )

        # tool step (through read-only sandbox)
        assert step.tool
        try:
            ev = sandbox.dispatch(step.tool, step.args)
        except SandboxViolation as exc:
            if runlog is not None:
                runlog.event("sandbox_blocked", tool=step.tool, error=str(exc))
            raise
        if store is not None:
            store.append(ev)
        if runlog is not None:
            runlog.tool(step.tool, ev.evidence_id, ev.summary)
        if step.facts:
            _apply_llm_facts(board, step.facts, toolkit.evidence)
        else:
            _update_board_from_evidence(board, step, ev)

        # ── 每轮结束落 checkpoint ──
        if ckpt_dir is not None:
            _save_checkpoint(
                ckpt_dir, round_i, board, toolkit.evidence,
                getattr(planner, "_phase", 0), suspicious,
            )

        if not board.has_progress_vs(prev):
            stagnant += 1
        else:
            stagnant = 0
        prev = FactBoard(
            confirmed=list(board.confirmed),
            excluded=list(board.excluded),
            pending=list(board.pending),
        )
        if stagnant >= 2:
            msg = "连续两轮事实板无进展，移交人工"
            if ckpt_dir is not None:
                _save_checkpoint(
                    ckpt_dir, round_i, board, toolkit.evidence,
                    getattr(planner, "_phase", 0), suspicious,
                    status="handoff", message=msg,
                )
            return KernelResult(
                status="handoff",
                fact_board=board,
                evidence=toolkit.evidence,
                message=msg,
                rounds=round_i,
            )

    msg = "预算耗尽（轮次）"
    if ckpt_dir is not None:
        _save_checkpoint(
            ckpt_dir, max_rounds, board, toolkit.evidence,
            getattr(planner, "_phase", 0), suspicious,
            status="unfinished", message=msg,
        )
    return KernelResult(
        status="unfinished",
        fact_board=board,
        evidence=toolkit.evidence,
        message=msg,
        rounds=max_rounds,
    )


def _apply_llm_facts(board: FactBoard, facts: list[dict], evidence) -> None:
    """LLM 驱动的事实板更新：只采纳真实存在的 evidence_id，防止编造。

    - confirm / exclude 都是「对世界状态的断言」，必须挂至少一条真实证据；
      过滤后零有效证据 = 无效断言，直接丢弃（不静默降级成待验证，避免污染
      推测板与下一轮上下文、也避免奖励模型乱发无证据断言）。
    - pending 是假设/猜想，允许暂时无证据。
    """
    known = {e.evidence_id for e in evidence}
    for f in facts:
        op = f.get("op")
        ids = [e for e in (f.get("evidence_ids") or []) if e in known]
        text = str(f.get("text", ""))
        if op in {"confirm", "exclude"}:
            if not ids:
                continue
            item = FactItem(text=text, evidence_ids=ids)
            (board.confirmed if op == "confirm" else board.excluded).append(item)
        else:  # pending：假设，允许暂时无证据
            board.pending.append(FactItem(text=text, evidence_ids=ids))


def _update_board_from_evidence(board: FactBoard, step: PlanStep, ev) -> None:
    from perf_agent.models import Evidence

    assert isinstance(ev, Evidence)
    q = ev.query
    nums = ev.numbers
    if q == "compare_wait_present":
        if float(nums.get("wait_present_ratio", 0)) >= 0.35:
            board.confirmed.append(
                FactItem(
                    text="主线程 WaitForPresent 占帧比高，倾向 GPU 瓶颈",
                    evidence_ids=[ev.evidence_id],
                )
            )
        else:
            board.excluded.append(
                FactItem(
                    text=(
                        "WaitForPresent marker 缺失（release 包常见），"
                        "不代表不在等呈现；呈现链路看 swappy/present 覆盖率"
                    ),
                    evidence_ids=[ev.evidence_id],
                )
            )
    elif q == "compare_wait_commands":
        if float(nums.get("wait_commands_ratio", 0)) >= 0.25:
            board.confirmed.append(
                FactItem(
                    text="渲染线程 WaitForCommands 高，倾向主线程拖慢（CPU 分支）",
                    evidence_ids=[ev.evidence_id],
                )
            )
        else:
            board.excluded.append(
                FactItem(text="WaitForCommands 不明显", evidence_ids=[ev.evidence_id])
            )
    elif q == "compare_loading_overlap":
        if float(nums.get("loading_overlap_ratio", 0)) >= 0.20:
            board.confirmed.append(
                FactItem(
                    text="长帧与加载重叠比高，倾向 Loading 分支",
                    evidence_ids=[ev.evidence_id],
                )
            )
        else:
            board.excluded.append(
                FactItem(text="加载重叠不明显", evidence_ids=[ev.evidence_id])
            )
    elif q == "compare_long_frame_wait":
        ratio = float(nums.get("long_frame_wait_ratio", 0))
        gpu_wait = float(nums.get("long_frame_wait_gpu_ratio", 0))
        present = float(nums.get("long_frame_wait_present_ratio", 0))
        gpu_known = float(nums.get("long_frame_wait_gpu_known", 1.0)) >= 1.0
        if ratio >= 0.35:
            if gpu_known:
                wait_detail = f"其中等 GPU 唤醒 {gpu_wait:.0%}"
            else:
                wait_detail = "等 GPU/呈现唤醒不可判（阻塞函数/唤醒源缺失，勿把 0 当排除）"
            board.confirmed.append(
                FactItem(
                    text=(
                        f"长帧内主线程 {ratio:.0%} 时间在等待，{wait_detail}"
                        f"（呈现链路 swappy/present 覆盖 {present:.0%}，≠ 等待时间占比）"
                    ),
                    evidence_ids=[ev.evidence_id],
                )
            )
        else:
            board.excluded.append(
                FactItem(
                    text=f"长帧主线程等待占比仅 {ratio:.0%}，长帧不是被主线程等待撑长的",
                    evidence_ids=[ev.evidence_id],
                )
            )
    elif q == "compare_present_pipeline":
        measured = float(nums.get("present_pipeline_measured", 0)) >= 1.0
        cls = str(nums.get("present_pipeline_class") or "").strip()
        if not measured or cls in ("", "unavailable"):
            board.pending.append(
                FactItem(
                    text="Present 管线延迟未测量（缺 GPU completion/PendingRelease/QueuedBuffer）",
                    evidence_ids=[ev.evidence_id],
                    expected_if_true="counter_track 出现三类 [F] 阶段样本",
                )
            )
        elif cls == "pacing":
            board.confirmed.append(
                FactItem(
                    text=(
                        "Present 管线偏 pacing：GPU 较早完成，后段在等 VSync/Frame Pacing"
                        f"（GPU {float(nums.get('present_gpu_completion_ms', 0)):.1f}ms / "
                        f"Queue {float(nums.get('present_queued_buffer_ms', 0)):.1f}ms）"
                    ),
                    evidence_ids=[ev.evidence_id],
                )
            )
        elif cls == "gpu_bound":
            board.confirmed.append(
                FactItem(
                    text=(
                        "Present 管线偏 gpu_bound：GPU completion 偏晚"
                        f"（{float(nums.get('present_gpu_completion_ms', 0)):.1f}ms）"
                    ),
                    evidence_ids=[ev.evidence_id],
                )
            )
        elif cls == "queue_backpressure":
            board.confirmed.append(
                FactItem(
                    text=(
                        "Present 管线偏 queue_backpressure：QueuedBuffer 段偏长"
                        f"（{float(nums.get('present_queued_buffer_ms', 0)):.1f}ms）"
                    ),
                    evidence_ids=[ev.evidence_id],
                )
            )
        else:
            board.confirmed.append(
                FactItem(
                    text=f"Present 管线已测量，class={cls}",
                    evidence_ids=[ev.evidence_id],
                )
            )
    elif q == "compare_runnable":
        if float(nums.get("runnable_ratio", 0)) >= 0.30:
            board.confirmed.append(
                FactItem(
                    text="关键线程 Runnable 占比高，倾向调度/抢核",
                    evidence_ids=[ev.evidence_id],
                )
            )
        else:
            board.excluded.append(
                FactItem(text="Runnable 排队不明显", evidence_ids=[ev.evidence_id])
            )
        if float(nums.get("thermal_throttled", 0)) >= 1.0:
            board.confirmed.append(
                FactItem(
                    text="存在过热降频标记，优先建议控环境重测",
                    evidence_ids=[ev.evidence_id],
                )
            )
    elif q == "compare_thermal":
        peak = float(nums.get("thermal_peak_c", 0))
        base_peak = float(nums.get("base_thermal_peak_c", 0))
        thr = float(nums.get("thermal_throttled", 0)) >= 1.0
        if peak >= 45.0 or thr:
            board.confirmed.append(
                FactItem(
                    text=(
                        f"温度佐证：窗口峰值 {peak:.1f}°C（基线 {base_peak:.1f}°C）"
                        f"{'，叠加热降频标记' if thr else ''}"
                    ),
                    evidence_ids=[ev.evidence_id],
                )
            )
        else:
            board.excluded.append(
                FactItem(
                    text=f"温度佐证：窗口峰值 {peak:.1f}°C，未到热墙佐证线",
                    evidence_ids=[ev.evidence_id],
                )
            )
    elif q == "compare_perf_frames":
        measured = float(nums.get("perf_measured", 0)) >= 1.0
        script_up = float(nums.get("perf_script_share", 0)) > float(nums.get("base_perf_script_share", 0)) + 0.10
        gc_up = float(nums.get("perf_gc_share", 0)) > float(nums.get("base_perf_gc_share", 0)) + 0.05
        coverage = float(nums.get("perf_symbol_coverage", 1.0))
        if not measured:
            board.pending.append(
                FactItem(
                    text="逐帧 perf 归因未测量，不能据此排除脚本或 GC",
                    evidence_ids=[ev.evidence_id],
                )
            )
        else:
            if not script_up:
                board.excluded.append(
                    FactItem(
                        text="超预算帧里业务 C# 方法占比未升高（帧级口径，样本足够）",
                        evidence_ids=[ev.evidence_id],
                    )
                )
            if coverage < 0.5:
                board.pending.append(
                    FactItem(
                        text=f"GC 不可判：符号覆盖仅 {coverage:.0%}，栈顶多为地址",
                        evidence_ids=[ev.evidence_id],
                    )
                )
            elif not gc_up:
                board.excluded.append(
                    FactItem(text="GC 未解释回归（符号覆盖足够）", evidence_ids=[ev.evidence_id])
                )
        if script_up or gc_up:
            board.confirmed.append(
                FactItem(
                    text="存在脚本或 GC 升高信号（逐帧归因）",
                    evidence_ids=[ev.evidence_id],
                )
            )
    elif q == "frame_samples":
        frames = nums.get("frames", "")
        measured = float(nums.get("perf_measured", 0)) >= 1.0
        if measured:
            board.confirmed.append(
                FactItem(
                    text=f"逐帧 Top 函数（超预算帧 + 正常对照）: {str(frames)[:400]}",
                    evidence_ids=[ev.evidence_id],
                )
            )
        else:
            board.pending.append(
                FactItem(
                    text="没有逐帧 Top 函数（perf 归因不可用）",
                    evidence_ids=[ev.evidence_id],
                )
            )
    elif q == "compare_cpu_subsystems":
        lifted = []
        for name, cur_k, base_k in (
            ("physics", "physics_ms", "base_physics_ms"),
            ("anim", "anim_ms", "base_anim_ms"),
            ("ui", "ui_rebuild_ms", "base_ui_rebuild_ms"),
            ("net", "net_ms", "base_net_ms"),
        ):
            cur_v = float(nums.get(cur_k, 0))
            base_v = float(nums.get(base_k, 0))
            if cur_v > max(0.3, base_v * 1.5):
                lifted.append(f"{name} {base_v:.2f}→{cur_v:.2f}")
        if lifted:
            board.confirmed.append(
                FactItem(
                    text="CPU 子系统升高: " + ", ".join(lifted),
                    evidence_ids=[ev.evidence_id],
                )
            )
        else:
            board.excluded.append(
                FactItem(text="物理/动画/UI/网络分项无明显抬升", evidence_ids=[ev.evidence_id])
            )
    elif q == "compare_hitch_sources":
        hitches = []
        if float(nums.get("shader_compile_ratio", 0)) >= float(nums.get("base_shader_compile_ratio", 0)) + 0.03:
            hitches.append("shader_compile")
        if float(nums.get("io_wait_ratio", 0)) >= float(nums.get("base_io_wait_ratio", 0)) + 0.05:
            hitches.append("io_wait")
        if float(nums.get("alloc_kb_frame", 0)) >= float(nums.get("base_alloc_kb_frame", 0)) + 64:
            hitches.append("alloc")
        if hitches:
            board.confirmed.append(
                FactItem(
                    text="卡顿源信号: " + ",".join(hitches),
                    evidence_ids=[ev.evidence_id],
                )
            )
        else:
            board.excluded.append(
                FactItem(text="编译/IO/分配尖峰不明显", evidence_ids=[ev.evidence_id])
            )
    elif q == "compare_memory_pressure":
        if float(nums.get("memory_pressure", 0)) >= 0.7:
            board.confirmed.append(
                FactItem(text="内存压力偏高", evidence_ids=[ev.evidence_id])
            )
        else:
            board.excluded.append(
                FactItem(text="内存压力不明显", evidence_ids=[ev.evidence_id])
            )
    elif q == "compare_gpu_stats":
        base_bw = float(nums.get("base_gpu_read_bw_during", 0))
        cur_bw = float(nums.get("gpu_read_bw_during", 0))
        base_busy = float(nums.get("base_gpu_busy_avg_during", 0))
        cur_busy = float(nums.get("gpu_busy_avg_during", 0))
        base_freq = float(nums.get("base_gpu_freq_min_during", 0))
        cur_freq = float(nums.get("gpu_freq_min_during", 0))
        base_particles = float(nums.get("base_particles", 0))
        cur_particles = float(nums.get("particles", 0))
        base_setpass = float(nums.get("base_setpass", 0))
        cur_setpass = float(nums.get("setpass", 0))
        base_dc = float(nums.get("base_dc", 0))
        cur_dc = float(nums.get("dc", 0))

        bw_available = base_bw > 0 or cur_bw > 0
        busy_ok = float(nums.get("gpu_busy_assertable", 1.0)) >= 1.0
        if "utilization" in str(nums.get("gpu_fill_missing") or "").lower():
            busy_ok = False
        busy_available = busy_ok and (base_busy > 0 or cur_busy > 0)
        bw_up = bw_available and cur_bw > base_bw * 1.2
        busy_up = busy_available and cur_busy >= 85 and cur_busy >= base_busy + 10
        particles_up = cur_particles >= max(base_particles * 1.5, base_particles + 500)
        setpass_up = cur_setpass >= max(base_setpass * 1.5, base_setpass + 50)
        dc_up = base_dc > 0 and cur_dc >= max(base_dc * 1.5, base_dc + 100)
        gpu_throttle = (
            base_freq > 0 and cur_freq > 0 and cur_freq < base_freq * 0.9
        )

        pieces = []
        if bw_up:
            pieces.append(f"读带宽 {base_bw:.0f}→{cur_bw:.0f}")
        if busy_up:
            pieces.append(f"GPU Busy {base_busy:.0f}%→{cur_busy:.0f}%")
        if dc_up:
            pieces.append(f"DrawCall {base_dc:.0f}→{cur_dc:.0f}")
        if particles_up:
            pieces.append(f"粒子 {base_particles:.0f}→{cur_particles:.0f}")
        if setpass_up:
            pieces.append(f"SetPass {base_setpass:.0f}→{cur_setpass:.0f}")

        if pieces:
            if not bw_available:
                pieces.append("带宽证据缺失(无 Snapdragon 数据)")
            if not busy_ok:
                pieces.append("Busy%不可判(缺utilization)")
            board.confirmed.append(
                FactItem(
                    text="GPU 侧指标升高: " + ", ".join(pieces),
                    evidence_ids=[ev.evidence_id],
                )
            )
        else:
            board.excluded.append(
                FactItem(
                    text="GPU 粒子/SetPass/Busy/带宽均无明显抬升",
                    evidence_ids=[ev.evidence_id],
                )
            )

        if gpu_throttle:
            board.confirmed.append(
                FactItem(
                    text=(
                        f"GPU 最低频率下降 {base_freq:.0f}→{cur_freq:.0f}MHz，"
                        "存在降频竞争假设（需先排除热/功耗）"
                    ),
                    evidence_ids=[ev.evidence_id],
                )
            )
    elif q == "spot_check_other_sessions":
        if float(nums.get("spot_skipped", 0)) >= 1.0:
            board.confirmed.append(
                FactItem(
                    text="定点验证跳过：无其他可用局可对照",
                    evidence_ids=[ev.evidence_id],
                )
            )
        elif float(nums.get("spot_consistent", 0)) >= 1.0:
            board.confirmed.append(
                FactItem(text="其他局定点验证方向一致", evidence_ids=[ev.evidence_id])
            )
        else:
            board.pending.append(
                FactItem(
                    text="定点验证未完全一致",
                    evidence_ids=[ev.evidence_id],
                    expected_if_true="复核是否偶发，或回去继续挖",
                )
            )
    elif q == "compare_gpu_fill":
        scale = float(nums.get("shader_scale", 0))
        work = float(nums.get("work_scale", 0))
        if scale >= 1.3 or work >= 1.3:
            board.confirmed.append(
                FactItem(
                    text=(
                        f"填充/着色工作量升高（着色核心 ×{scale:.2f}，"
                        f"busy×频率 ×{work:.2f}）"
                    ),
                    evidence_ids=[ev.evidence_id],
                )
            )
        else:
            board.excluded.append(
                FactItem(
                    text="填充/着色工作量倍率不明显",
                    evidence_ids=[ev.evidence_id],
                )
            )
    elif q == "present_marker_status":
        board.pending.append(
            FactItem(
                text=f"呈现/命令 marker 可测性: {ev.summary}",
                evidence_ids=[ev.evidence_id],
            )
        )
    elif q == "compare_top_functions":
        board.confirmed.append(
            FactItem(text=f"热点函数已对比: {ev.summary}", evidence_ids=[ev.evidence_id])
        )

    # clear pending that were just tested
    if step.hypothesis:
        board.pending = [p for p in board.pending if step.hypothesis not in p.text]


def run_kernel_directions(
    sessions: list[SessionMetrics],
    ranges: list[SuspiciousRange],
    *,
    max_rounds: int = 8,
    runlog: Any | None = None,
    store: Any | None = None,
    checkpoint_root: str | Path | None = None,
) -> list[tuple[SuspiciousRange, KernelResult]]:
    """B9 方向间编排：一个方向查完，用**全新的** board / evidence / 上下文跑下一个方向。

    run_kernel 每次调用都会新建 ReadOnlyToolkit 与 FactBoard，而 build_context 本就是
    「每轮从 store 无状态重建」——所以遍历多个区间天然等价于「方向间清空窗口再重组」，
    方向之间不残留任何上一方向的推理上下文（只有 append-only 的 runlog/store 共享）。
    """
    results: list[tuple[SuspiciousRange, KernelResult]] = []
    for i, rng in enumerate(ranges):
        ckpt = None
        if checkpoint_root is not None:
            safe = re.sub(r"[^0-9A-Za-z_.-]+", "_", rng.pair_id) or f"dir{i + 1}"
            ckpt = Path(checkpoint_root) / f"{i + 1:02d}_{safe}"
        if runlog is not None:
            runlog.event(
                "direction_start",
                direction=i + 1,
                pair_id=rng.pair_id,
                branch=rng.branch.value,
                device=rng.device,
                scene_segment=rng.scene_segment,
            )
        kernel = run_kernel(
            sessions,
            rng,
            max_rounds=max_rounds,
            runlog=runlog,
            store=store,
            checkpoint_dir=ckpt,
        )
        if runlog is not None:
            runlog.event(
                "direction_done",
                direction=i + 1,
                pair_id=rng.pair_id,
                status=kernel.status,
                rounds=kernel.rounds,
            )
        results.append((rng, kernel))
    return results
