from __future__ import annotations

from typing import Any

# B6：锁定卡顿段后，取「3 个长帧 + 1 个干净帧」做逐帧对照，看同一个函数在
# 长帧里占比高、在干净帧里占比低，从而把「哪个函数变重了」和「帧节奏」对上。
# 这里只做纯渲染（不碰数据来源），供 compare_perf_frames / frame_contrast 工具
# 以及报告、上下文共用。


def _fmt_ms(value: Any) -> str:
    try:
        return f"{float(value):.1f}"
    except (TypeError, ValueError):
        return "?"


def _share_cell(frame: dict[str, Any], key: str) -> str:
    for item in frame.get("top") or []:
        if item.get("key") == key:
            try:
                return f"{float(item.get('share', 0.0)):.0%}"
            except (TypeError, ValueError):
                return "?"
    return "-"


def build_frame_contrast(
    frames: list[dict[str, Any]] | None, long_n: int = 3
) -> dict[str, Any] | None:
    """从逐帧 perf 归因里挑出「long_n 个最长超预算帧 + 1 个样本最多的干净帧」，
    生成 B6 逐帧对照表。没有可用帧时返回 None。"""
    frames = [f for f in (frames or []) if isinstance(f, dict)]
    overs = sorted(
        (f for f in frames if f.get("over_budget")),
        key=lambda f: -float(f.get("dur_ms", 0.0) or 0.0),
    )
    longs = overs[: max(1, int(long_n))]
    normals = [f for f in frames if not f.get("over_budget")]
    normals.sort(key=lambda f: -int(f.get("samples", 0) or 0))
    clean = normals[0] if normals else None
    selected = list(longs) + ([clean] if clean else [])
    if not selected:
        return None

    cols = [
        (f.get("frame_seq"), "干净" if not f.get("over_budget") else "长帧", f)
        for f in selected
    ]

    # 函数并集：按长帧里出现的顺序（每个长帧 top 已按样本降序），取前几个即可。
    order: dict[str, str] = {}
    func_keys: list[str] = []
    for f in longs:
        for item in f.get("top") or []:
            k = item.get("key")
            if not k or k in order:
                continue
            order[k] = str(item.get("name") or k)
            func_keys.append(k)
    func_keys = func_keys[:6]

    lines: list[str] = []
    # 表 1：被选中的帧本身（帧#/类型/时长/样本）
    lines.append("| 帧# | 类型 | 时长ms | 样本 |")
    lines.append("|---|---|---|---|")
    for seq, kind, f in cols:
        flag = "" if f.get("ms_reported", True) else "（仅出现过）"
        lines.append(
            f"| {seq} | {kind}{flag} | {_fmt_ms(f.get('dur_ms'))} | "
            f"{int(f.get('samples', 0) or 0)} |"
        )
    lines.append("")

    # 表 2：函数 × 帧 的占比矩阵（长帧高、干净帧低 = 这个函数是回归热点）
    if func_keys:
        header = "| 函数（身份键） | " + " | ".join(f"帧{seq}" for seq, _, _ in cols) + " |"
        sep = "|" + "---|" * (len(cols) + 1)
        lines.append(header)
        lines.append(sep)
        for k in func_keys:
            name = order[k]
            if len(name) > 40:
                name = name[:39] + "…"
            cells = " | ".join(_share_cell(f, k) for _, _, f in cols)
            lines.append(f"| {name} | {cells} |")
    else:
        lines.append("(长帧无可用函数样本，无法做函数级对照)")

    return {
        "longs": longs,
        "clean": clean,
        "frames": selected,
        "func_keys": func_keys,
        "table": "\n".join(lines),
    }
