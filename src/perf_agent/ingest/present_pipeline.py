"""Present 管线延迟：GPU completion → PendingRelease → QueuedBuffer。

用 FrameTimeline / SurfaceFlinger 侧 `[F]` 计数器样本的时间戳，把超预算帧拆成
「提交后多久 GPU 完 / 完后多久 PendingRelease / 再多久进 QueuedBuffer」。

用来区分：
  - pacing：GPU 早完，后段在等 VSync / Frame Pacing
  - gpu_bound：GPU completion 偏晚
  - queue_backpressure：QueuedBuffer 段偏长（swapchain 背压）

缺 counter 时 measured=False，调用方应优雅降级（不影响现有 swappy 覆盖率路径）。
"""

from __future__ import annotations

import statistics
from bisect import bisect_left
from dataclasses import dataclass
from typing import Callable, Iterable, Sequence

QueryFn = Callable[[str], list[dict[str, str]]]


STAGE_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("gpu_completion", ("gpu completion", "gpu_completion")),
    ("pending_release", ("pendingrelease", "pending_release", "pending release")),
    ("queued_buffer", ("queuedbuffer", "queued_buffer", "queued buffer")),
)


@dataclass(frozen=True)
class FrameSpan:
    ts_ns: int
    end_ns: int


@dataclass
class PresentPipelineStats:
    measured: bool = False
    frames_matched: int = 0
    gpu_completion_ms: float = 0.0  # median: frame_start → GPU completion
    pending_release_ms: float = 0.0  # median: GPU completion → PendingRelease
    queued_buffer_ms: float = 0.0  # median: PendingRelease → QueuedBuffer
    classification: str = "unavailable"  # pacing|gpu_bound|queue_backpressure|mixed|unavailable
    source: str = ""  # counter track names used
    note: str = ""


def normalize_track_name(name: str) -> str:
    return "".join(ch for ch in (name or "").lower() if ch.isalnum() or ch.isspace()).strip()


def match_stage_key(track_name: str) -> str | None:
    norm = normalize_track_name(track_name)
    compact = norm.replace(" ", "")
    for key, patterns in STAGE_PATTERNS:
        for pat in patterns:
            needle = pat.replace(" ", "")
            if needle in compact:
                return key
    return None


def classify_present_pipeline(
    gpu_ms: float,
    pending_ms: float,
    queued_ms: float,
    budget_ms: float,
) -> str:
    """单帧三阶段延迟 → 粗分类。budget_ms<=0 时不可用。"""
    if budget_ms <= 0:
        return "unavailable"
    gpu_ms = max(0.0, float(gpu_ms))
    pending_ms = max(0.0, float(pending_ms))
    queued_ms = max(0.0, float(queued_ms))
    after_gpu = pending_ms + queued_ms

    if gpu_ms >= 0.5 * budget_ms and gpu_ms >= after_gpu:
        return "gpu_bound"
    if queued_ms >= 0.4 * budget_ms and queued_ms >= gpu_ms:
        return "queue_backpressure"
    if gpu_ms < 0.35 * budget_ms and after_gpu >= max(gpu_ms, 0.25 * budget_ms):
        return "pacing"
    if gpu_ms >= 0.35 * budget_ms and gpu_ms >= after_gpu:
        return "gpu_bound"
    if after_gpu > gpu_ms:
        if queued_ms >= pending_ms and queued_ms >= 0.2 * budget_ms:
            return "queue_backpressure"
        return "pacing"
    return "mixed"


def _first_at_or_after(sorted_ts: Sequence[int], t0: int) -> int | None:
    i = bisect_left(sorted_ts, t0)
    if i >= len(sorted_ts):
        return None
    return int(sorted_ts[i])


def pair_frame_stages(
    frames: Sequence[FrameSpan],
    stages: dict[str, Sequence[int]],
    *,
    budget_ms: float,
    slack_ms: float | None = None,
) -> list[dict[str, float | str]]:
    """给每帧找 frame_start 之后的三阶段时间戳，产出逐帧延迟。"""
    gpu_ts = list(stages.get("gpu_completion") or [])
    pend_ts = list(stages.get("pending_release") or [])
    queue_ts = list(stages.get("queued_buffer") or [])
    if not (gpu_ts and pend_ts and queue_ts):
        return []
    gpu_ts.sort()
    pend_ts.sort()
    queue_ts.sort()
    slack_ns = int((slack_ms if slack_ms is not None else max(budget_ms * 2.0, 16.0)) * 1_000_000)
    out: list[dict[str, float | str]] = []
    for fr in frames:
        deadline = fr.end_ns + slack_ns
        g = _first_at_or_after(gpu_ts, fr.ts_ns)
        if g is None or g > deadline:
            continue
        p = _first_at_or_after(pend_ts, g)
        if p is None or p > deadline:
            continue
        q = _first_at_or_after(queue_ts, p)
        if q is None or q > deadline:
            continue
        gpu_ms = (g - fr.ts_ns) / 1_000_000.0
        pending_ms = (p - g) / 1_000_000.0
        queued_ms = (q - p) / 1_000_000.0
        out.append(
            {
                "gpu_completion_ms": gpu_ms,
                "pending_release_ms": pending_ms,
                "queued_buffer_ms": queued_ms,
                "class": classify_present_pipeline(gpu_ms, pending_ms, queued_ms, budget_ms),
            }
        )
    return out


def aggregate_present_pipeline(
    per_frame: Sequence[dict[str, float | str]],
    *,
    source: str = "",
) -> PresentPipelineStats:
    if not per_frame:
        return PresentPipelineStats(
            measured=False,
            classification="unavailable",
            source=source,
            note="Present 管线 counter 未能匹配到超预算帧",
        )
    gpu = [float(r["gpu_completion_ms"]) for r in per_frame]
    pend = [float(r["pending_release_ms"]) for r in per_frame]
    queued = [float(r["queued_buffer_ms"]) for r in per_frame]
    classes = [str(r["class"]) for r in per_frame]
    # majority vote; ties → mixed
    counts: dict[str, int] = {}
    for c in classes:
        counts[c] = counts.get(c, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    top_class, top_n = ranked[0]
    if len(ranked) > 1 and ranked[1][1] == top_n:
        classification = "mixed"
    else:
        classification = top_class
    return PresentPipelineStats(
        measured=True,
        frames_matched=len(per_frame),
        gpu_completion_ms=round(statistics.median(gpu), 3),
        pending_release_ms=round(statistics.median(pend), 3),
        queued_buffer_ms=round(statistics.median(queued), 3),
        classification=classification,
        source=source,
        note=(
            f"Present 管线匹配 {len(per_frame)} 帧；中位 "
            f"GPU completion={statistics.median(gpu):.2f}ms，"
            f"PendingRelease={statistics.median(pend):.2f}ms，"
            f"QueuedBuffer={statistics.median(queued):.2f}ms → {classification}"
        ),
    )


def load_stage_timestamps(query: QueryFn) -> tuple[dict[str, list[int]], str]:
    """从 counter_track 捞三类 Present 管线样本时间戳。"""
    try:
        tracks = query(
            """
            SELECT id, name
            FROM counter_track
            WHERE lower(name) LIKE '%gpu completion%'
               OR lower(name) LIKE '%pendingrelease%'
               OR lower(name) LIKE '%pending release%'
               OR lower(name) LIKE '%queuedbuffer%'
               OR lower(name) LIKE '%queued buffer%'
            """
        )
    except Exception:  # noqa: BLE001 — TP 缺表/语法时由调用方降级
        return {}, ""
    by_stage: dict[str, list[int]] = {
        "gpu_completion": [],
        "pending_release": [],
        "queued_buffer": [],
    }
    used_names: list[str] = []
    for row in tracks:
        name = str(row.get("name") or "")
        key = match_stage_key(name)
        if key is None:
            continue
        tid = str(row.get("id") or "").strip()
        if not tid or tid in ("[NULL]", "NULL"):
            continue
        try:
            samples = query(
                f"""
                SELECT ts
                FROM counter
                WHERE track_id = {int(float(tid))}
                ORDER BY ts
                """
            )
        except Exception:  # noqa: BLE001
            continue
        ts_list = by_stage[key]
        before = len(ts_list)
        for s in samples:
            try:
                ts_list.append(int(float(s["ts"])))
            except (KeyError, TypeError, ValueError):
                continue
        if len(ts_list) > before and name not in used_names:
            used_names.append(name)
    for key in by_stage:
        by_stage[key] = sorted(set(by_stage[key]))
    return by_stage, ", ".join(used_names)


def compute_present_pipeline(
    query: QueryFn,
    frames: Iterable[FrameSpan],
    *,
    budget_ms: float,
    only_over_budget: bool = True,
) -> PresentPipelineStats:
    stages, source = load_stage_timestamps(query)
    if not all(stages.get(k) for k in ("gpu_completion", "pending_release", "queued_buffer")):
        missing = [
            k
            for k in ("gpu_completion", "pending_release", "queued_buffer")
            if not stages.get(k)
        ]
        return PresentPipelineStats(
            measured=False,
            classification="unavailable",
            source=source,
            note=f"Present 管线 counter 缺失: {', '.join(missing)}",
        )
    budget_ns = budget_ms * 1_000_000.0
    spans = [
        fr
        for fr in frames
        if (not only_over_budget) or (fr.end_ns - fr.ts_ns) > budget_ns
    ]
    if not spans:
        return PresentPipelineStats(
            measured=False,
            classification="unavailable",
            source=source,
            note="无超预算帧，跳过 Present 管线延迟",
        )
    per_frame = pair_frame_stages(spans, stages, budget_ms=budget_ms)
    return aggregate_present_pipeline(per_frame, source=source)
