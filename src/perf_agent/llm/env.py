from __future__ import annotations

import os
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[3]


def load_dotenv(path: Path | None = None) -> None:
    """把项目根 `.env` 的 KEY=VALUE 填进 os.environ（不覆盖已存在的变量）。

    这样把 DEEPSEEK_API_KEY / PERF_AGENT_LLM 写进 .env 即可，无需每次开新窗口设临时变量。
    """
    p = path or (_PROJECT_ROOT / ".env")
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val
