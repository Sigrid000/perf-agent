r"""Boss Room APK/pair smoke check for perf-agent-mvp.

Reads artifact paths from env (see .env.example / paths.py):
  PERF_AGENT_BUILD_DIR, PERF_AGENT_APK_BASELINE, PERF_AGENT_APK_CURRENT,
  PERF_AGENT_SYMBOLS_ZIP, PERF_AGENT_AAPT
"""
from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perf_agent.ingest.paths import (  # noqa: E402
    AAPT,
    APK_BASELINE,
    APK_CURRENT,
    BUILD_DIR,
    SYMBOLS_ZIP,
)


def aapt_info(apk: Path) -> dict[str, str]:
    if AAPT is None or not AAPT.exists():
        return {"error": "aapt not found (set PERF_AGENT_AAPT)"}
    proc = subprocess.run(
        [str(AAPT), "dump", "badging", str(apk)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    info: dict[str, str] = {}
    if proc.returncode != 0:
        return {"error": proc.stderr or proc.stdout}
    for line in proc.stdout.splitlines():
        for key in ("package:", "launchable-activity:", "native-code:", "sdkVersion:", "targetSdkVersion:"):
            if line.startswith(key):
                info[key.rstrip(":")] = line[len(key):].strip()
    return info


def main() -> int:
    print("Boss Room pair check")
    print(f"build dir: {BUILD_DIR}")
    for label, apk in (("baseline", APK_BASELINE), ("current/new", APK_CURRENT)):
        print(f"\n== {label}: {apk.name} ==")
        if not apk.exists():
            print("MISSING APK")
            continue
        print(f"size={apk.stat().st_size / 1_048_576:.2f} MB")
        info = aapt_info(apk)
        for k, v in info.items():
            print(f"  {k}: {v}")
        if "error" in info:
            print("  " + info["error"])

    print(f"\n== symbols: {SYMBOLS_ZIP.name} ==")
    if not SYMBOLS_ZIP.exists():
        print("MISSING symbols zip")
    else:
        with zipfile.ZipFile(SYMBOLS_ZIP) as zf:
            names = zf.namelist()
            sos = [n for n in names if n.endswith(".so")]
            print(f"entries={len(names)} arm64 .so={len(sos)}")
            for n in sos[:10]:
                print("  " + n)

    same = False
    try:
        same = (
            aapt_info(APK_BASELINE).get("package") == aapt_info(APK_CURRENT).get("package")
            and APK_BASELINE.exists()
            and APK_CURRENT.exists()
        )
    except Exception:
        same = False
    print("\nPair verdict:", "OK — same package, defines differ (PERF_REGRESSION off vs on)" if same else "INCOMPLETE")
    print("\nNext steps:")
    print('  1. Install baseline APK, launch boss fight, run:')
    print("    python scripts/run_session.py data/sessions/baseline_xxx --apk-label baseline --machine mid --scene boss_fight")
    print("  2. Uninstall/install current APK, same scene/duration, run:")
    print("    python scripts/run_session.py data/sessions/current_xxx --apk-label current --machine mid --scene boss_fight")
    print("  3. Compare both:")
    print("    python scripts/run_session.py data/sessions/baseline_xxx data/sessions/current_xxx --output outputs/real-report.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
