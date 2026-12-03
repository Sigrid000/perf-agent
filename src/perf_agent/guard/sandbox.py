from __future__ import annotations

from typing import Any, Protocol

from perf_agent.models import Evidence

# Only these read-only tools may ever be dispatched by the kernel.
READ_ONLY_TOOL_ALLOWLIST: frozenset[str] = frozenset(
    {
        "compare_wait_present",
        "compare_wait_commands",
        "compare_loading_overlap",
        "compare_long_frame_wait",
        "compare_runnable",
        "compare_thermal",
        "compare_cpu_subsystems",
        "compare_hitch_sources",
        "compare_memory_pressure",
        "compare_gpu_stats",
        "compare_gpu_fill",
        "present_marker_status",
        "compare_present_pipeline",
        "compare_perf_frames",
        "compare_function_diff",
        "frame_samples",
        "frame_contrast",
        "compare_script_gc",
        "compare_top_functions",
        "spot_check_other_sessions",
        "list_signals",
        "query",
    }
)

# Defensive tripwires: if an identifier ever smuggles a mutating verb, refuse.
_FORBIDDEN_SUBSTRINGS = (
    "write",
    "delete",
    "remove",
    "rm ",
    "shutdown",
    "reboot",
    "exec",
    "subprocess",
    "shell",
    "sudo",
    "mount",
    "chmod",
    "curl",
    "wget",
)


class SandboxViolation(PermissionError):
    """Raised when a tool call is outside the read-only allowlist."""


class _Dispatchable(Protocol):
    evidence: list[Evidence]

    def dispatch(self, name: str, args: dict[str, Any] | None = None) -> Evidence: ...


class ReadOnlySandbox:
    """Permission sandbox wrapping the toolkit's tool dispatch.

    The kernel never calls the raw toolkit directly; every tool step goes
    through this gate which enforces an allowlist and rejects mutating verbs.
    """

    def __init__(
        self,
        toolkit: _Dispatchable,
        *,
        allowlist: frozenset[str] | None = None,
    ):
        self._toolkit = toolkit
        self._allow = allowlist or READ_ONLY_TOOL_ALLOWLIST

    @property
    def evidence(self) -> list[Evidence]:
        return self._toolkit.evidence

    def is_allowed(self, name: str) -> bool:
        if name not in self._allow:
            return False
        low = name.lower()
        return not any(bad in low for bad in _FORBIDDEN_SUBSTRINGS)

    def dispatch(self, name: str, args: dict[str, Any] | None = None) -> Evidence:
        if name not in self._allow:
            raise SandboxViolation(f"tool not in read-only allowlist: {name!r}")
        low = name.lower()
        for bad in _FORBIDDEN_SUBSTRINGS:
            if bad in low:
                raise SandboxViolation(f"tool name looks mutating ({bad!r}): {name!r}")
        if not callable(getattr(self._toolkit, "dispatch", None)):
            raise SandboxViolation("toolkit has no dispatch()")
        return self._toolkit.dispatch(name, args)

    def describe(self) -> dict[str, Any]:
        return {"allowed_tools": sorted(self._allow)}
