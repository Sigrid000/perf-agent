from __future__ import annotations

from perf_agent.models import SessionMetrics
from perf_agent.shell.compare import find_function_diff


def _session(
    session_id: str,
    version: str,
    rows: list[tuple[str, str, int]],
) -> SessionMetrics:
    total = sum(n for _, _, n in rows) or 1
    return SessionMetrics(
        device="Pixel 7",
        version=version,
        session_id=session_id,
        scene_segment="boss_ult",
        perf_measured=True,
        perf_over_budget_samples=total,
        perf_top_over_budget=[
            {"key": key, "name": name, "samples": n, "share": n / total}
            for key, name, n in rows
        ],
    )


def test_function_diff_按身份键对齐而不是按同名():
    base = _session(
        "baseline1",
        "baseline",
        [
            ("Assembly-CSharp::BossAI.Update()", "BossAI.Update()", 40),
            ("libunity.so!PlayerLoop", "PlayerLoop", 10),
        ],
    )
    cur = _session(
        "current1",
        "current",
        [
            ("OtherAssembly::BossAI.Update()", "BossAI.Update()", 40),
            ("Assembly-CSharp::BossAI.Update()", "BossAI.Update()", 10),
        ],
    )
    diffs = find_function_diff([base, cur])
    deltas = {d.key: round(d.delta, 4) for d in diffs}

    assert deltas["OtherAssembly::BossAI.Update()"] == 0.8
    assert deltas["Assembly-CSharp::BossAI.Update()"] == -0.6
    assert deltas["libunity.so!PlayerLoop"] == -0.2
    # 展示名可以相同（同名方法），身份键必须分开
    assert len({d.key for d in diffs if d.name == "BossAI.Update()"}) == 2


def test_function_diff_样本不足标不可用():
    base = _session("baseline1", "baseline", [("A::Foo()", "Foo()", 40), ("A::Bar()", "Bar()", 10)])
    cur = _session("current1", "current", [("A::Foo()", "Foo()", 5), ("A::Bar()", "Bar()", 45)])
    diffs = {d.key: d for d in find_function_diff([base, cur])}

    assert diffs["A::Bar()"].delta > 0
    assert diffs["A::Bar()"].reliable is False   # 基线只有 10 个样本（<20）
    assert diffs["A::Foo()"].reliable is False   # 当前只有 5 个样本


def test_function_diff_没有逐帧归因就不给结论():
    base = SessionMetrics(device="Pixel 7", version="baseline", session_id="b1", scene_segment="boss_ult")
    cur = SessionMetrics(device="Pixel 7", version="current", session_id="c1", scene_segment="boss_ult")
    assert find_function_diff([base, cur]) == []
