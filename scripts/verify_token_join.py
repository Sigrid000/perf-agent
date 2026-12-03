"""验证 B 方案：应用帧 fs.frame_token / fs.frame_token_for 是否能 JOIN 上系统 FrameTimeline。

用法：
    python scripts/verify_token_join.py <trace_path>
"""
from __future__ import annotations

import sys
from pathlib import Path
from collections import Counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from perf_agent.ingest.paths import TRACE_PROCESSOR
from perf_agent.ingest.trace_processor import query_csv
from perf_agent.ingest.reduce import _fs_token_by_frame, _display_info_by_token


def main() -> int:
    if len(sys.argv) != 2:
        print("用法: python scripts/verify_token_join.py <trace_path>")
        return 2

    trace = Path(sys.argv[1])
    tp = Path(TRACE_PROCESSOR)
    if not trace.exists():
        print(f"trace 不存在: {trace}")
        return 1

    print("=" * 70)
    print(f"trace: {trace}")
    print("=" * 70)

    # 1) 游戏侧上报了多少帧 token 配对
    token_by_frame = _fs_token_by_frame(trace, tp=tp)
    print(f"\n[游戏侧] fs.frame_token 配对帧数：{len(token_by_frame)}")
    if token_by_frame:
        items = list(token_by_frame.items())[:10]
        print("  样例（app_frame -> token）：", items)
    else:
        print("  空：游戏未写入 fs.frame_token（检查 libfsprobe AChoreographer 路径 / API≥33）。")

    # 2) 系统 FrameTimeline 表：行数 + 哪个进程
    rows_all = query_csv(
        trace,
        "SELECT upid, COUNT(*) AS n FROM actual_frame_timeline_slice GROUP BY upid ORDER BY n DESC",
        tp=tp,
    )
    print(f"\n[系统侧] actual_frame_timeline_slice 行数：{sum(int(r['n']) for r in rows_all) if rows_all else 0}")
    print("  按 upid 分布：")
    for r in rows_all:
        print(f"    upid={r['upid']} rows={r['n']}")

    # 2b) 看看有没有与游戏进程同名的进程（帮你确认 upid 对应的包名）
    procs = query_csv(
        trace,
        "SELECT upid, pid, name FROM process ORDER BY upid",
        tp=tp,
    ) if rows_all else []
    print("  进程列表：")
    for r in (procs or [])[:20]:
        print(f"    upid={r['upid']} pid={r['pid']} name={r['name']}")

    # 3) 尝试 JOIN：fs.frame_token 命中 display_frame_token / surface_frame_token
    if token_by_frame:
        info_by_token, source = _display_info_by_token(trace, tp=tp)
        hit_display = 0
        hit_surface = 0
        missed = 0
        detail: list[tuple[int, int, str]] = []  # (frame, token, hit_col)
        for frame, token in list(token_by_frame.items())[:50]:
            info = info_by_token.get(token)
            if info:
                # 判断命中哪列
                hit_col = "?"
                detail.append((frame, token, hit_col))
                # 这里没法直接知道命中哪列，稍后重查
            else:
                missed += 1

        # 精确统计：分别看 token 是否出现在 display_frame_token / surface_frame_token 列
        dft_vals = query_csv(
            trace,
            "SELECT DISTINCT display_frame_token AS t FROM actual_frame_timeline_slice WHERE display_frame_token IS NOT NULL AND display_frame_token != '' AND display_frame_token != '[NULL]'",
            tp=tp,
        )
        sft_vals = query_csv(
            trace,
            "SELECT DISTINCT surface_frame_token AS t FROM actual_frame_timeline_slice WHERE surface_frame_token IS NOT NULL AND surface_frame_token != '' AND surface_frame_token != '[NULL]'",
            tp=tp,
        )
        dft_set = {int(float(r["t"])) for r in dft_vals if r.get("t") not in (None, "", "[NULL]")}
        sft_set = {int(float(r["t"])) for r in sft_vals if r.get("t") not in (None, "", "[NULL]")}

        hit_d = hit_s = miss = 0
        for frame, token in token_by_frame.items():
            if token in dft_set:
                hit_d += 1
            if token in sft_set:
                hit_s += 1
            if token not in dft_set and token not in sft_set:
                miss += 1

        total = len(token_by_frame)
        print(f"\n[JOIN 验证] fs.frame_token vs 系统 FrameTimeline token（前 {total} 帧）")
        print(f"  命中 display_frame_token：{hit_d}/{total} ({hit_d/total:.1%})" if total else "  (无游戏 token)")
        print(f"  命中 surface_frame_token：{hit_s}/{total} ({hit_s/total:.1%})" if total else "  (无游戏 token)")
        print(f"  双列都未命中：{miss}/{total}" if total else "  (无游戏 token)")

        # 4) 样例
        print("\n  典型样例：")
        shown = 0
        for frame, token in token_by_frame.items():
            hit_col = []
            if token in dft_set:
                hit_col.append("display")
            if token in sft_set:
                hit_col.append("surface")
            col = "+".join(hit_col) if hit_col else "MISS"
            print(f"    app_frame={frame} token={token} -> {col}")
            shown += 1
            if shown >= 8:
                break

        if hit_d == total:
            print("\n结论：B 方案可用 —— fs.frame_token 能 JOIN 上 system display_frame_token，应用帧与显示帧可精确配对。")
        elif hit_s == total:
            print("\n结论：fs.frame_token 只命中 surface_frame_token，与 vivo 系统表不一致（surface 列在本机为空），需要 fallback。")
        else:
            print("\n结论：部分命中，需进一步比对 trace 中 fs.frame_token 与 display_frame_token 的取值范围。")
    else:
        print("\n[结论] 没有采集到 fs.frame_token。请检查：")
        print("  1. 构建时是否传了 -fsProbe on，且 Plugins 里是带 token 的新 libfsprobe.so；")
        print("  2. 设备 API ≥ 33（AChoreographer vsyncId）；更老系统写不出可 JOIN 的 token；")
        print("  3. Perfetto 采集是否打开了 atrace/app 计数器（ATrace_setCounter 才进 trace）。")

    print("\n" + "=" * 70)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
