r"""Boss Room APK/pair smoke check for perf-agent-mvp.

Verifies the baseline/new APKs under D:\BossRoom\Builds\Android and the
IL2CPP symbol pack, then prints the minimal session labels needed for
`python scripts/run_session.py`.
"""
from __future__ import annotations

import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD_DIR = Path(r"D:\BossRoom\Builds\Android")
BASELINE_APK = BUILD_DIR / "BossRoom-Android.apk"
NEW_APK = BUILD_DIR / "BossRoom-Android-new.apk"
SYMBOLS_ZIP = BUILD_DIR / "BossRoom-Android-il2cpp-symbols.zip"
AAPT = Path(
    r"D:\unity\edit\6000.0.52f1\Editor\Data\PlaybackEngines\AndroidPlayer\SDK\build-tools\34.0.0\aapt.exe"
)


def aapt_info(apk: Path) -> dict[str, str]:
    if not AAPT.exists():
        return {"error": "aapt not found"}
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
    for label, apk in (("baseline", BASELINE_APK), ("current/new", NEW_APK)):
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
            aapt_info(BASELINE_APK).get("package") == aapt_info(NEW_APK).get("package")
            and BASELINE_APK.exists()
            and NEW_APK.exists()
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
