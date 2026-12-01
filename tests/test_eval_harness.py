from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_eval_harness_passes():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "eval" / "harness.py")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "FAIL" not in proc.stdout
    assert "eval cases passed" in proc.stdout
