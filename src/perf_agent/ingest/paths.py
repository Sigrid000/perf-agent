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
#   PERF_AGENT_LLVM_BIN     — dir with llvm-symbolizer (Unity Android NDK); required for TP bundle
TOOLS = _env_path("PERF_AGENT_TOOLS_ROOT") or (ROOT / "tools")


def _default_build_dir() -> Path:
    override = _env_path("PERF_AGENT_BUILD_DIR")
    if override is not None:
        return override
    # Prefer a real BossRoom export over an empty repo placeholder.
    for cand in (ROOT / "builds", Path(r"D:\BossRoom\Builds\Android")):
        try:
            if cand.is_dir() and any(cand.glob("*.apk")):
                return cand
        except OSError:
            continue
    return ROOT / "builds"


BUILD_DIR = _default_build_dir()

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


def _default_symbols_zip() -> Path:
    """Prefer a versioned Unity IL2CPP symbols pack over the legacy fixed name.

    Legacy ``BossRoom-Android-il2cpp-symbols.zip`` is often left stale after a
    rebuild; newer ``*IL2CPP*.symbols.zip`` / dated packs should win when the
    env override is unset. Runtime Build ID matching in ``symbols.py`` still
    decides the final pack per session.
    """
    override = _env_path("PERF_AGENT_SYMBOLS_ZIP")
    if override is not None:
        return override
    if BUILD_DIR.is_dir():
        ranked: list[tuple[int, float, Path]] = []
        for path in BUILD_DIR.glob("*.zip"):
            name = path.name.lower()
            if "symbol" not in name:
                continue
            score = 0
            if "il2cpp" in name:
                score -= 2
            if name == "bossroom-android-il2cpp-symbols.zip":
                score += 5  # demote legacy default
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = 0.0
            ranked.append((score, -mtime, path))
        if ranked:
            ranked.sort()
            return ranked[0][2]
    return BUILD_DIR / "BossRoom-Android-il2cpp-symbols.zip"


SYMBOLS_ZIP = _default_symbols_zip()
AAPT = _env_path("PERF_AGENT_AAPT")

# Optional local Unity/NDK paths used only when symbolizing perf.data from build cache.
UNITY_BUILD_CACHE = _env_path("PERF_AGENT_UNITY_BUILD_CACHE")


def _default_llvm_bin() -> Path | None:
    """TraceProcessor ``bundle --symbol-paths`` needs llvm-symbolizer on PATH."""
    override = _env_path("PERF_AGENT_LLVM_BIN")
    if override is not None:
        return override
    rel = Path("Editor/Data/PlaybackEngines/AndroidPlayer/NDK/toolchains/llvm/prebuilt/windows-x86_64/bin")
    roots = [
        Path(r"D:\unity\edit"),
        Path(r"C:\Program Files\Unity\Hub\Editor"),
        Path(r"D:\Unity\Hub\Editor"),
    ]
    for root in roots:
        try:
            if not root.is_dir():
                continue
            direct = root / "6000.0.52f1" / rel
            if (direct / "llvm-symbolizer.exe").is_file():
                return direct
            for editor in sorted(root.glob("*"), reverse=True):
                cand = editor / rel
                if (cand / "llvm-symbolizer.exe").is_file():
                    return cand
        except OSError:
            continue
    return None


LLVM_BIN = _default_llvm_bin()

BUDGET_MS = 10.83
