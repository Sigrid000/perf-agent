from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.kernel.loop import run_kernel  # noqa: E402
from perf_agent.models import SessionMetrics  # noqa: E402
from perf_agent.shell.pipeline import run_shell  # noqa: E402

FIXTURE = ROOT / "data" / "fixtures" / "boss_room_mid.json"


def _load() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _for_current(raw: dict[str, Any], fn: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    for row in raw["sessions"]:
        if row.get("version") == "current":
            fn(row)
    return raw


# --- mutators ---------------------------------------------------------------
def _mut_cpu(raw: dict[str, Any]) -> dict[str, Any]:
    def f(row: dict[str, Any]) -> None:
        row["wait_present_ratio"] = 0.12
        row["wait_commands_ratio"] = 0.52
        row["particles"] = 800
        row["setpass"] = 85
        row["gpu_busy_avg_during"] = 0
        row["gpu_read_bw_during"] = 0
        row["loading_overlap_ratio"] = 0.0

    return _for_current(raw, f)


def _mut_loading(raw: dict[str, Any]) -> dict[str, Any]:
    def f(row: dict[str, Any]) -> None:
        row["loading_overlap_ratio"] = 0.55
        row["wait_present_ratio"] = 0.12
        row["particles"] = 800
        row["setpass"] = 85

    return _for_current(raw, f)


def _mut_thermal(raw: dict[str, Any]) -> dict[str, Any]:
    return _for_current(raw, lambda row: row.__setitem__("thermal_throttled", True))


def _mut_unusable(raw: dict[str, Any]) -> dict[str, Any]:
    def f(row: dict[str, Any]) -> None:
        row["usable"] = False
        row["unusable_reason"] = "eval: 采集损坏"

    return _for_current(raw, f)


CASES: list[dict[str, Any]] = [
    {
        "name": "gpu_particle_regression",
        "mutate": None,
        "device": "mid",
        "expect_branch": "gpu",
        "expect_status": "concluded",
        "expect_contains": ["GPU"],
    },
    {
        "name": "cpu_wait_commands",
        "mutate": _mut_cpu,
        "device": "mid",
        "expect_branch": "cpu",
        "expect_status": "concluded",
        "expect_contains": ["CPU"],
    },
    {
        "name": "loading_overlap",
        "mutate": _mut_loading,
        "device": "mid",
        "expect_branch": "loading",
        "expect_status": "concluded",
        "expect_contains": [],
    },
    {
        "name": "thermal_gated",
        "mutate": _mut_thermal,
        "expect_no_ranges": True,
    },
    {
        "name": "unusable_data",
        "mutate": _mut_unusable,
        "expect_no_ranges": True,
    },
]


def run_case(case: dict[str, Any]) -> dict[str, Any]:
    raw = _load()
    if case.get("mutate"):
        raw = case["mutate"](copy.deepcopy(raw))
    sessions = [SessionMetrics(**row) for row in raw["sessions"]]
    budget = float(raw.get("frame_budget_ms", 10.83))
    shell = run_shell(sessions, frame_budget_ms=budget)
    ranges = [r for r in shell.ranges if case.get("device") is None or r.device == case["device"]]

    result: dict[str, Any] = {"name": case["name"], "pass": False, "detail": ""}

    if case.get("expect_no_ranges"):
        result["pass"] = len(ranges) == 0
        result["detail"] = f"ranges={len(ranges)} (expected 0)"
        return result

    if not ranges:
        result["detail"] = "no suspicious range produced"
        return result

    target = ranges[0]
    kernel = run_kernel(sessions, target)
    branch = target.branch.value
    message = kernel.message or ""
    ok = True
    reasons: list[str] = []
    if case.get("expect_branch") and branch != case["expect_branch"]:
        ok = False
        reasons.append(f"branch={branch} != {case['expect_branch']}")
    if case.get("expect_status") and kernel.status != case["expect_status"]:
        ok = False
        reasons.append(f"status={kernel.status} != {case['expect_status']}")
    for token in case.get("expect_contains", []):
        if token not in message:
            ok = False
            reasons.append(f"missing token {token!r}")
    result["pass"] = ok
    result["detail"] = f"branch={branch} status={kernel.status} " + ("; ".join(reasons) or "ok")
    return result


def run_all() -> list[dict[str, Any]]:
    return [run_case(case) for case in CASES]


def main() -> int:
    results = run_all()
    failed = 0
    for res in results:
        flag = "PASS" if res["pass"] else "FAIL"
        if not res["pass"]:
            failed += 1
        print(f"[{flag}] {res['name']}: {res['detail']}")
    print(f"\n{len(results) - failed}/{len(results)} eval cases passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
