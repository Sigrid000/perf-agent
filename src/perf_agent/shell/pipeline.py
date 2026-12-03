from __future__ import annotations

from dataclasses import dataclass, field

from perf_agent.models import SessionMetrics, SuspiciousRange
from perf_agent.shell.compare import (
    FunctionDiff,
    SegmentAgg,
    aggregate_usable,
    find_function_diff,
    find_regressions,
)
from perf_agent.shell.triage import build_suspicious_ranges


@dataclass
class ShellResult:
    aggregates: list[SegmentAgg]
    unusable: list[SessionMetrics]
    ranges: list[SuspiciousRange]
    notes: list[str]
    function_diffs: list[FunctionDiff] = field(default_factory=list)


def run_shell(sessions: list[SessionMetrics], *, frame_budget_ms: float = 10.83) -> ShellResult:
    """
    Deterministic shell (doc steps 1–5):
    receive → usability → baseline compare → triage.

    时间对齐 / 符号还原不在外壳里做：ingest（``ingest_session_dir``）入库前已经完成
    BOOTTIME 对齐、simpleperf 符号化与 MethodMap 映射，外壳只吃 ``SessionMetrics``。
    定点验证也不在外壳强制：结论前由内核 ``run_kernel`` 在 draw_conclusion 时自动跑
    ``spot_check_other_sessions``（不依赖规划器/模型记得调）。
    """
    notes: list[str] = []
    # 把项目帧预算回填到每局，保证 ingest 与 fixture 两条路径口径一致，
    # 也让上下文静态区能正确展示「帧预算/超预算帧」定义。
    for s in sessions:
        if not s.frame_budget_ms:
            s.frame_budget_ms = float(frame_budget_ms)

    for s in sessions:
        for note in s.notes:
            notes.append(f"{s.device}/{s.session_id}: {note}")
    unusable = [s for s in sessions if not s.usable]
    for u in unusable:
        notes.append(f"排除 {u.device}/{u.session_id}: {u.unusable_reason}")

    aggs = aggregate_usable(sessions)
    notes.append(f"可用聚合段数={len(aggs)}（0 token 批量对比）")

    flags = find_regressions(sessions, budget_ms=frame_budget_ms)
    notes.append(f"回归候选={len(flags)}")

    function_diffs = find_function_diff(sessions)
    if function_diffs:
        top = function_diffs[0]
        suffix = "" if top.reliable else "（样本不足，只能报「出现过」）"
        notes.append(
            f"函数级 diff={len(function_diffs)} 条（同一段内按函数身份键聚合超预算帧占比）："
            f"抬升最大 {top.key} {top.baseline_share:.1%}→{top.current_share:.1%}{suffix}"
        )
    else:
        notes.append("函数级 diff 无条目（缺逐帧归因，或差量低于门限）")

    ranges = build_suspicious_ranges(sessions, flags)
    # Hard gate: thermal → do not enter code root-cause for that range
    gated: list[SuspiciousRange] = []
    for r in ranges:
        if r.thermal_note.startswith("当前局标记过热降频"):
            notes.append(f"热门槛拦截 {r.pair_id}: {r.thermal_note}")
            continue
        gated.append(r)
    notes.append(f"进入内核的可疑区间={len(gated)}")
    return ShellResult(
        aggregates=aggs, unusable=unusable, ranges=gated, notes=notes, function_diffs=function_diffs
    )
