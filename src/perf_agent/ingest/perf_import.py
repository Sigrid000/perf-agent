from __future__ import annotations

import subprocess
from pathlib import Path

from perf_agent.ingest.paths import SIMPLEPERF_WIN


def dump_perf_proto(perf_data: Path, out_proto: Path, *, exe: Path | None = None) -> dict:
    """把 perf.data 转成 Perfetto Trace proto（`simpleperf dump`）。

    这是参考文档 A4 的「simpleperf 进同一时间线」做法：proto 里带每条样本的
    ts / utid / callstack，trace_processor 读后会出现 `cpu_profile_stack_sample`
    表，于是可以按帧窗口 join 统计「长帧里主线程在跑什么函数」。

    Windows 版 simpleperf 没有 `script`，但 `dump` 通常可用；失败时调用方应
    降级到 `report` 的全局口径（不能据此排除脚本/GC）。
    """
    sp = Path(exe or SIMPLEPERF_WIN)
    if not perf_data.exists():
        return {"ok": False, "reason": f"missing {perf_data}"}
    out_proto.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [str(sp), "dump", "-i", str(perf_data)],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b"")[:400].decode("utf-8", "replace")
        return {"ok": False, "reason": f"simpleperf dump failed ({proc.returncode}): {err}"}
    data = proc.stdout or b""
    if not data:
        return {"ok": False, "reason": "simpleperf dump produced empty output"}
    out_proto.write_bytes(data)
    return {"ok": True, "proto": str(out_proto), "bytes": out_proto.stat().st_size}
