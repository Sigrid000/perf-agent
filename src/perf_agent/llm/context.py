from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

# Appendix B (B8): 上下文按「稳定 → 易变」排序。
#   前缀（STATIC + CONTRACT + MANUAL）每轮逐字节不变 → 服务端 prompt cache
#   命中，费用约降到 1/10；易变的 EVIDENCE（本轮工具结果）追加在最后。
#   当前任务 TASK 靠末尾放置（近因偏差：贴近输出端，质量更高）。
#   注意：不要把「当前时间」这类每轮都变的内容写进 STATIC，否则前缀失效、缓存不命中。
_SECTION_ORDER = (
    "STATIC",
    "CONTRACT",
    "MANUAL",
    "FACT_BOARD",
    "TASK",
    "EVIDENCE",
)

# 设备分档 → 人类可读标签（B8 静态区要写清机型分档）。
_DEVICE_TIER_LABEL = {
    "high": "高端/旗舰",
    "mid": "中端",
    "low": "低端/入门",
}

# 约定帧预算取「目标帧时间的约 65%」（附录背景第（2）条 / B8 静态配置），
# 用于把预算反推成目标帧率给人看，仅作说明、不参与任何计算。
_BUDGET_AS_TARGET_FRACTION = 0.65


@dataclass
class ContextBudget:
    max_chars: int = 6000
    max_evidence: int = 12  # 子 Agent / 硬上限兜底
    max_manual_chars: int = 2600
    # B9 方向内：只保留最近约 4 条「工具明细」，更早的折叠成单行占位。
    max_recent_evidence: int = 4
    # B9 最后手段（压缩）：折叠明细超过此数 → 用「保留四项」的摘要替代占位。
    compress_after: int = 40


def _clip(text: str, n: int) -> str:
    text = (text or "").strip()
    if n <= 0 or len(text) <= n:
        return text
    return text[: max(0, n - 1)].rstrip() + "…"


def _kv_numbers(numbers: dict[str, Any], limit: int = 4) -> str:
    items = []
    for key, val in numbers.items():
        if isinstance(val, (int, float)):
            items.append(f"{key}={val}")
        elif isinstance(val, str) and len(val) <= 24:
            items.append(f"{key}={val}")
        if len(items) >= limit:
            break
    return ", ".join(items)


def _evidence_line(ev: Any) -> str:
    nums = _kv_numbers(getattr(ev, "numbers", {}) or {})
    summary = _clip(getattr(ev, "summary", ""), 160)
    tail = f" | {nums}" if nums else ""
    return f"- [{ev.evidence_id}] {ev.query}: {summary}{tail}"


def _board_lines(board: Any) -> list[str]:
    """把板拆成两块（附录 B7）：事实板（已确认/已排除，须挂证据）与推测板
    （待验证的假设，仅供下轮继续追、不能当事实引用进终稿）。"""

    def block(bucket: Any, label: str, *, with_expect: bool = False) -> list[str]:
        out: list[str] = []
        for item in bucket or []:
            eids = ",".join(getattr(item, "evidence_ids", []) or [])
            tag = f" <{eids}>" if eids else ""
            extra = ""
            if with_expect:
                exp = getattr(item, "expected_if_true", None)
                if exp:
                    extra = f"（若成立: {_clip(exp, 120)}）"
            out.append(f"- ({label}) {_clip(getattr(item, 'text', ''), 180)}{tag}{extra}")
        return out

    facts = block(getattr(board, "confirmed", []), "已确认") + block(
        getattr(board, "excluded", []), "已排除"
    )
    guesses = block(getattr(board, "pending", []), "待验证", with_expect=True)
    lines = ["【事实板】有证据的结论（已确认/已排除）"]
    lines += facts if facts else ["- (空)"]
    lines += ["【推测板】待验证的假设（不能当事实引用）"]
    lines += guesses if guesses else ["- (空)"]
    return lines


def _device_tier_label(device: str) -> str:
    key = (device or "").strip().lower()
    return _DEVICE_TIER_LABEL.get(key, device or "未知")


def _target_fps_note(frame_budget_ms: float) -> str:
    if frame_budget_ms <= 0:
        return ""
    frame_ms = frame_budget_ms / _BUDGET_AS_TARGET_FRACTION
    fps = round(1000.0 / frame_ms) if frame_ms > 0 else 0
    pct = int(_BUDGET_AS_TARGET_FRACTION * 100)
    return f"，≈目标 {fps}FPS 的 {pct}% 口径"


def _static_block(suspicious: Any, tools: Iterable[str]) -> str:
    """静态区：角色 + 项目配置（机型分档、帧预算）+ 工具清单。

    这一块每轮完全相同，放在最前面让服务端缓存前缀。绝不能塞「当前时间」等易变内容。
    """
    device = getattr(suspicious, "device", "")
    budget_ms = float(getattr(suspicious, "frame_budget_ms", 0.0) or 0.0)
    budget_txt = (
        f"{budget_ms:.2f}ms/帧{_target_fps_note(budget_ms)}"
        if budget_ms > 0
        else "未配置"
    )
    return "\n".join(
        [
            "角色：游戏性能下钻 Agent。流程=列 2~4 个可能原因→写预期证据→"
            "选最能区分的只读查询→更新事实板；最显眼的信号未必是根因。",
            f"机型分档：{device}（{_device_tier_label(device)}）｜帧预算：{budget_txt}"
            "（超预算帧 = 单帧时长 > 该预算）",
            f"可用只读工具：{', '.join(tools)}",
        ]
    )


def _folded_placeholder(folded: list[Any]) -> str | None:
    """B9 方向内：更早的明细折叠成「单行占位」，并标明可重跑，而不是直接丢弃。"""
    if not folded:
        return None
    first = getattr(folded[0], "evidence_id", "?")
    last = getattr(folded[-1], "evidence_id", "?")
    return (
        f"- [已折叠更早证据 {len(folded)} 条（{first}..{last}）；"
        "需要复核可按 trace_hash+query 重跑]"
    )


def _numbers_digest(folded: list[Any], limit: int = 20) -> str:
    """折叠明细的「关键读数」：每个证据只保留 ev_id/query/数字，丢冗长散文。

    数字是推理真正要用的东西，不能因压缩丢失；散文 summary 丢得起（证据库仍可查）。
    为控制体量，只取最近 limit 条，更早的仅提示可重跑。
    """
    rows: list[str] = []
    if len(folded) > limit:
        rows.append(f"  · （更早 {len(folded) - limit} 条仅存于证据库，可按 trace_hash 重跑）")
    for ev in folded[-limit:]:
        nums = _kv_numbers(getattr(ev, "numbers", {}) or {}, limit=4)
        rows.append(
            f"  · [{getattr(ev, 'evidence_id', '?')}] {getattr(ev, 'query', '')}: {nums or '-'}"
        )
    return "\n".join(rows)


def compress_state_summary(suspicious: Any, board: Any, evidence: Iterable[Any]) -> str:
    """B9 三级压缩（最后手段）：明细过长时写一段摘要再继续。

    摘要必须保留四样（否则丢细节后接不上）：
      1) 正在查哪个方向  2) 对比的是哪两局  3) 试过哪些查询  4) 还剩哪些未答问题。
    另加「关键读数」digest：把折叠证据的数字留下、只丢散文，尽量避免丢重要信息。
    这里用确定性摘要（不依赖模型），既贴合口径又避免模型编造。
    """
    evidence = list(evidence)
    branch = getattr(suspicious, "branch", "")
    branch = getattr(branch, "value", branch)
    queries: list[str] = []
    for ev in evidence:
        q = getattr(ev, "query", "")
        if q and q not in queries:
            queries.append(q)
    pending = [getattr(p, "text", "") for p in (getattr(board, "pending", []) or [])]
    tried = ", ".join(queries[:12]) + ("…" if len(queries) > 12 else "")
    remaining = "；".join(f"{_clip(t, 60)}" for t in pending[:4]) or "无"
    return "\n".join(
        [
            f"- 方向：{branch} / {getattr(suspicious, 'scene_segment', '')} / "
            f"pair={getattr(suspicious, 'pair_id', '')}",
            f"- 对比两局：{getattr(suspicious, 'baseline_session', '')} vs "
            f"{getattr(suspicious, 'current_session', '')}",
            f"- 已试查询（{len(queries)}）：{tried or '无'}",
            f"- 未答/待验证（{len(pending)}）：{remaining}",
            "- 关键读数（折叠明细的数字，供推理参考）：",
            _numbers_digest(evidence),
        ]
    )


def build_context(
    suspicious: Any,
    manual: str,
    board: Any,
    evidence: Iterable[Any],
    tools: Iterable[str],
    *,
    budget: ContextBudget | None = None,
    extra_task: str = "",
) -> str:
    """Assemble the fixed-order, cache-friendly, budget-trimmed context (appendix B8/B9)."""
    budget = budget or ContextBudget()
    evidence = list(evidence)

    # 当前任务靠末尾放（近因偏差）；这里只放 per-run 的定位信息，不放易变时间戳。
    task_lines = [
        f"device={suspicious.device} scene={suspicious.scene_segment} pair={suspicious.pair_id}",
        f"branch={getattr(suspicious.branch, 'value', suspicious.branch)}",
        f"triage_hint={_clip(suspicious.triage_hint, 300)}",
    ]
    if extra_task:
        task_lines.append(_clip(extra_task, 300))

    base = {
        "STATIC": _static_block(suspicious, tools),
        "CONTRACT": (
            "只输出一个 JSON 对象："
            '{"kind":"tool|draw_conclusion|ask_human","tool":..,"args":{"sql":..},'
            '"facts":[{"op":"confirm|exclude|pending","text":..,"evidence_ids":["ev_<n>"]}],'
            '"hypothesis":..,"expected_evidence":..,"conclusion_text":..,'
            '"claims_present_wait":true|false,"hop_evidence":[["标签","ev_<n>"]]}。'
            "claims_present_wait 必须显式表示结论是否主张『主线程在等呈现/等 GPU』"
            "（marker 缺失只能说不可判，填 false）。"
            "facts 用刚读到的证据更新事实板（引用真实 ev_ id）；"
            "query 工具传 args.sql（单条只读 SELECT）；"
            "draw_conclusion 的 hop_evidence 必须引用真实证据 id。"
        ),
        "MANUAL": _clip(manual, budget.max_manual_chars),
        "FACT_BOARD": "\n".join(_board_lines(board)) or "(empty)",
        "TASK": "\n".join(task_lines),
        "EVIDENCE": "(none)",
    }

    # B9 方向内：最近 max_recent_evidence 条保留明细，更早的进 folded。
    keep = max(0, budget.max_recent_evidence)
    recent_evs = evidence[-keep:] if keep else []
    folded_evs = evidence[:-keep] if keep else list(evidence)

    def evidence_block() -> str:
        lines: list[str] = []
        if folded_evs:
            if len(folded_evs) >= budget.compress_after:
                # 最后手段：明细太长 → 用「保留四项」的压缩摘要替代占位。
                lines.append("- 【压缩摘要：更早的明细已折叠】")
                lines.append(compress_state_summary(suspicious, board, folded_evs))
            else:
                ph = _folded_placeholder(folded_evs)
                if ph:
                    lines.append(ph)
        lines += [_evidence_line(ev) for ev in recent_evs]
        # B6 逐帧对照表：只要证据里带表就注入（跨轮稳定），放在证据区末尾。
        seen: set[str] = set()
        for ev in evidence:
            tbl = (getattr(ev, "numbers", {}) or {}).get("frame_contrast_table")
            if tbl and str(tbl) not in seen:
                seen.add(str(tbl))
                lines.append("")
                lines.append("【B6 逐帧对照：3 长帧 + 1 干净帧】")
                lines.append(str(tbl))
        return "\n".join(lines) if lines else "(none)"

    def render() -> str:
        base["EVIDENCE"] = evidence_block()
        return "\n\n".join(f"## {name}\n{base[name]}" for name in _SECTION_ORDER)

    # 仍超预算时，把最近的也逐条折叠进占位/摘要，直到放得下。
    while recent_evs and len(render()) > budget.max_chars:
        folded_evs.append(recent_evs.pop(0))
    text = render()

    if len(text) > budget.max_chars:
        # 最后手段：先把手册裁短。
        overflow = len(text) - budget.max_chars
        shorter = max(200, budget.max_manual_chars - overflow - 100)
        base["MANUAL"] = _clip(base["MANUAL"], shorter)
        text = render()

    # 兜底：任何情况下都不超过硬预算。
    if len(text) > budget.max_chars:
        text = _clip(text, budget.max_chars)
    return text


def sub_agent_context(
    branch: Any,
    manual: str,
    evidence: Iterable[Any],
    *,
    focus_queries: Iterable[str],
    budget: ContextBudget | None = None,
) -> str:
    """A sub-agent only receives its own slice: a branch manual + the few
    evidence records relevant to its focus queries (appendix B: 子 Agent 只拿自己那份)."""
    budget = budget or ContextBudget(max_chars=3000, max_evidence=6)
    focus = set(focus_queries)
    picked = [ev for ev in evidence if getattr(ev, "query", "") in focus]
    lines = [_evidence_line(ev) for ev in picked[-budget.max_evidence :]]
    body = "\n".join(lines) if lines else "(none)"
    text = "\n\n".join(
        [
            f"## BRANCH\n{getattr(branch, 'value', branch)}",
            f"## MANUAL\n{_clip(manual, budget.max_manual_chars)}",
            f"## EVIDENCE\n{body}",
        ]
    )
    return _clip(text, budget.max_chars)
