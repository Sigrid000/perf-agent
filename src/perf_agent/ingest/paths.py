from __future__ import annotations

import os
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
CONFIGS = ROOT / "configs"


def _env_path(name: str, default: Path | None = None) -> Path | None:
    raw = (os.environ.get(name) or "").strip()
    if raw:
        return Path(raw)
    return default


# External tool / artifact roots (set these instead of hardcoding drive letters).
#   PERF_AGENT_TOOLS_ROOT   — folder with platform-tools/, Perfetto/, simpleperf/, ...
#   PERF_AGENT_BUILD_DIR    — folder with BossRoom APKs + symbols zip
#   PERF_AGENT_TRACE_PROCESSOR / PERF_AGENT_SIMPLEPERF_WIN / PERF_AGENT_ADB — optional overrides
#   PERF_AGENT_SYMBOLS_ZIP  — optional override for IL2CPP symbols zip
#   PERF_AGENT_AAPT         — optional aapt.exe for APK checks
TOOLS = _env_path("PERF_AGENT_TOOLS_ROOT") or (ROOT / "tools")
BUILD_DIR = _env_path("PERF_AGENT_BUILD_DIR") or (ROOT / "builds")

DEFAULT_CAPTURES = ROOT / "data" / "sessions"

ADB = _env_path("PERF_AGENT_ADB") or (TOOLS / "platform-tools" / "adb.exe")
TRACE_PROCESSOR = _env_path("PERF_AGENT_TRACE_PROCESSOR") or (
    TOOLS / "Perfetto" / "trace_processor_shell.exe"
)
SIMPLEPERF_WIN = _env_path("PERF_AGENT_SIMPLEPERF_WIN") or (
    TOOLS / "simpleperf" / "bin" / "windows" / "x86_64" / "simpleperf.exe"
)
SIMPLEPERF_ANDROID = _env_path("PERF_AGENT_SIMPLEPERF_ANDROID") or (
    TOOLS / "simpleperf" / "bin" / "android" / "arm64" / "simpleperf"
)
SDP_LAUNCH = _env_path("PERF_AGENT_SDP_LAUNCH") or (TOOLS / "launch-sdp-CLEAN.ps1")
PERFETTO_CFG = CONFIGS / "bossroom_capture.cfg"

PACKAGE = "com.Unity.com.unity.multiplayer.samples.coop"
APK_BASELINE = _env_path("PERF_AGENT_APK_BASELINE") or (BUILD_DIR / "BossRoom-Android.apk")
APK_CURRENT = _env_path("PERF_AGENT_APK_CURRENT") or (BUILD_DIR / "BossRoom-Android-new.apk")
SYMBOLS_ZIP = _env_path("PERF_AGENT_SYMBOLS_ZIP") or (
    BUILD_DIR / "BossRoom-Android-il2cpp-symbols.zip"
)
AAPT = _env_path("PERF_AGENT_AAPT")

# Optional local Unity/NDK paths used only when symbolizing perf.data from build cache.
UNITY_BUILD_CACHE = _env_path("PERF_AGENT_UNITY_BUILD_CACHE")
LLVM_BIN = _env_path("PERF_AGENT_LLVM_BIN")

BUDGET_MS = 10.83
