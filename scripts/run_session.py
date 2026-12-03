from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.ingest.reduce import IngestError, ingest_session_dir
from perf_agent.ingest.sources import attach_gpu_sources
from perf_agent.ingest.summary import write_session_summaries
from perf_agent.guard.evidence_store import EvidenceStore
from perf_agent.guard.runlog import RunLog
from perf_agent.kernel.loop import run_kernel_directions
from perf_agent.report import render_multi_report
from perf_agent.shell.pipeline import run_shell


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze real Boss Room capture directories")
    parser.add_argument("session_dirs", nargs="+", type=Path)
    parser.add_argument("--trace-processor", type=Path, default=None)
    parser.add_argument("--budget-ms", type=float, default=10.83)
    parser.add_argument("--min-frames", type=int, default=30)
    parser.add_argument("--apk-label", choices=["baseline", "current"], default=None)
    parser.add_argument("--machine", type=str, default=None)
    parser.add_argument("--scene", type=str, default=None)
    parser.add_argument("--output", type=Path, default=ROOT / "outputs" / "real-report.md")
    args = parser.parse_args()

    sessions = []
    for session_dir in args.session_dirs:
        try:
            session = ingest_session_dir(
                session_dir,
                tp=args.trace_processor,
                budget_ms=args.budget_ms,
                min_frames=args.min_frames,
            )
        except IngestError as exc:
            print(f"ERROR {session_dir}: {exc}", file=sys.stderr)
            return 2
        attach_gpu_sources(session_dir, session, tp=args.trace_processor)
        if args.apk_label:
            session.version = args.apk_label
        if args.machine:
            session.device = args.machine
        if args.scene:
            session.scene_segment = args.scene
        sessions.append(session)
        print(
            f"{session.session_id}: usable={session.usable} over={session.over_budget_ratio:.1%} "
            f"p95={session.p95_frame_ms:.2f}ms long_frames={session.long_frame_count} "
            f"(>{session.long_frame_threshold_ms:.1f}ms) "
            f"long_wait={session.long_frame_wait_ratio:.1%} "
            f"gpu_wait={session.long_frame_wait_gpu_ratio:.1%} "
            f"present_marker={session.long_frame_wait_present_ratio:.1%} "
            f"dc={session.fs_dc_avg:.0f}"
        )
        for note in session.notes:
            print(f"  - {note}")

    # 每局输出固定口径摘要 JSON（schema 固定、类型稳定），供将来 json2parquet.py 转 Parquet 喂 DuckDB。
    summary_dir = ROOT / "outputs" / "session_summaries"
    written = write_session_summaries(sessions, summary_dir)
    print(f"session_summaries -> {summary_dir} ({len(written)} 文件)")

    runlog = RunLog(run_id=f"session_{args.output.stem}")
    runlog.event("ingest", sessions=[s.session_id for s in sessions])
    store = EvidenceStore(args.output.with_name("evidence.jsonl"))

    shell = run_shell(sessions, frame_budget_ms=args.budget_ms)
    for agg in shell.aggregates:
        print(
            f"  [聚合] {agg.version} n={agg.n} p95={agg.p95_frame_ms:.2f}ms "
            f"over={agg.over_budget_ratio:.1%} long_wait={agg.long_frame_wait_ratio:.1%} "
            f"gpu_wait={agg.long_frame_wait_gpu_ratio:.1%} "
            f"(present_marker={agg.long_frame_wait_present_ratio:.1%}) "
            f"dc={agg.dc_avg:.0f} particles={agg.particles:.0f} setpass={agg.setpass:.0f} "
            f"gpu_busy_during={agg.gpu_busy_avg_during:.1f} "
            f"gpu_freq_min_during={agg.gpu_freq_min_during:.0f}"
        )
    for fn in shell.function_diffs:
        print(
            f"  [函数级 diff] {fn.scene_segment} {fn.key} "
            f"{fn.baseline_share:.1%}→{fn.current_share:.1%} "
            f"({'可用' if fn.reliable else '样本不足'})"
        )

    # B9 方向间编排：每个可疑区间独立跑内核，方向之间状态隔离（清空窗口再重组）。
    directions = run_kernel_directions(
        sessions,
        shell.ranges,
        runlog=runlog,
        store=store,
        checkpoint_root=args.output.parent / "checkpoints",
    )
    for rng, kernel in directions:
        print(
            f"  [内核] {rng.pair_id} ({rng.branch.value}) status={kernel.status} "
            f"rounds={kernel.rounds} message={kernel.message}"
        )

    report = render_multi_report(shell, directions)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(report, encoding="utf-8")
    print(f"report={args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
