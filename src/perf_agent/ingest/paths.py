from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
CONFIGS = ROOT / "configs"
DEFAULT_CAPTURES = Path(r"D:\AndroidPerfTools\frame-drop-agent\data\sessions")
TOOLS = Path(r"D:\AndroidPerfTools")

ADB = TOOLS / "platform-tools" / "adb.exe"
TRACE_PROCESSOR = TOOLS / "Perfetto" / "trace_processor_shell.exe"
SIMPLEPERF_WIN = TOOLS / "simpleperf" / "bin" / "windows" / "x86_64" / "simpleperf.exe"
SIMPLEPERF_ANDROID = TOOLS / "simpleperf" / "bin" / "android" / "arm64" / "simpleperf"
SDP_LAUNCH = TOOLS / "launch-sdp-CLEAN.ps1"
PERFETTO_CFG = CONFIGS / "bossroom_capture.cfg"

PACKAGE = "com.Unity.com.unity.multiplayer.samples.coop"
APK_BASELINE = Path(r"D:\BossRoom\Builds\Android\BossRoom-Android.apk")
BUDGET_MS = 10.83
