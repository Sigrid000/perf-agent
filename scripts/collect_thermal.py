"""采集设备温度，作为「热墙」锚点（不依赖 PerfDog），按设备开机时间(BOOTTIME)对齐。

数据来源（免 root，按优先级）：
  1) `adb shell dumpsys thermalservice` —— CPU/GPU/SOC/SKIN/BATTERY 等当前温度 +
     Thermal Status + 阈值（大多数机型可用，推荐）；
  2) sysfs `/sys/class/thermal/thermal_zone*/temp` —— 部分机型 shell 可读，兜底。

时间对齐（关键）：
  每个样本在同一条 adb 里先 `cat /proc/uptime`（设备开机秒数 ≈ Perfetto 的
  CLOCK_BOOTTIME），再读温度。这样温度就落在和 trace 帧/频率同一条时间轴上，
  可按帧窗口取「窗口内峰值/状态」，精度约秒级。

用法：
    # 采集期间轮询（推荐：duration≈本局时长，和 perfetto 同时跑）
    python scripts\\collect_thermal.py data\\sessions\\<本次> --duration 60 --interval 3
    # 单次快照
    python scripts\\collect_thermal.py data\\sessions\\<本次>
    # 多设备指定序列号 / 指定来源
    python scripts\\collect_thermal.py data\\sessions\\<本次> --serial <序列号> --source dumpsys
    # 离线：从已保存文本解析
    python scripts\\collect_thermal.py --from-file dumpsys.txt --out <目录>

输出：
    <session>/thermal_timeseries.csv  boot_s,thermal_status,peak_c,<每 zone 温度>
    <session>/thermal_summary.json    全局峰值、状态、阈值、series 摘要
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ADB = Path(r"D:\AndroidPerfTools\platform-tools\adb.exe")

STATUS_LABELS = {
    0: "NONE",
    1: "LIGHT",
    2: "MODERATE",
    3: "SEVERE",
    4: "CRITICAL",
    5: "EMERGENCY",
    6: "SHUTDOWN",
}

_MARK = "__THERMAL__"

# 一次 adb：先开机时间，再 dumpsys（温度）。
_DUMPSYS_SH = f"cat /proc/uptime; echo {_MARK}; dumpsys thermalservice"
# 兜底：先开机时间，再遍历 sysfs thermal_zone。
_SYSFS_SH = (
    f'cat /proc/uptime; echo {_MARK}; '
    'for z in /sys/class/thermal/thermal_zone*; do '
    '  t=$(cat "$z/type" 2>/dev/null); '
    '  v=$(cat "$z/temp" 2>/dev/null); '
    '  echo "$z|$t|$v"; '
    'done'
)

_TEMP_RE = re.compile(
    r"Temperature\{mValue=([-\d.]+),\s*mType=(\d+),\s*mName=([^,]+),\s*mStatus=(\d+)\}"
)
_THRESH_RE = re.compile(
    r"TemperatureThreshold\{mType=(\d+),\s*mName=([^,]+),\s*mHotThrottlingThresholds=\[([^\]]*)\]"
)
_STATUS_RE = re.compile(r"Thermal Status:\s*(-?\d+)")
_SECTION_BREAKS = (
    "Temperature static",
    "Current cooling",
    "Temperature headroom",
    "Thermal Status",
    "ThermalEventListeners",
    "ThermalStatusListeners",
    "IsStatusOverride",
    "HAL Ready",
    "HAL connection",
)


def _to_celsius(raw: str) -> float | None:
    """sysfs temp 常见单位是毫摄氏度（45000）或摄氏度（45）。"""
    raw = raw.strip()
    if raw in ("", "NULL"):
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if abs(value) > 1000:
        value /= 1000.0
    if value <= -40 or value >= 200:
        return None
    return value


def _boot_s(left: str) -> float | None:
    tokens = left.strip().split()
    if not tokens:
        return None
    try:
        return float(tokens[0])
    except ValueError:
        return None


def _parse_sysfs(text: str) -> list[dict[str, object]]:
    zones: list[dict[str, object]] = []
    for line in text.splitlines():
        parts = line.strip().split("|")
        if len(parts) != 3:
            continue
        zone, ztype, temp_raw = (p.strip() for p in parts)
        if not temp_raw:
            continue
        temp_c = _to_celsius(temp_raw)
        if temp_c is None:
            continue
        zones.append(
            {
                "name": ztype or zone,
                "type": ztype or "unknown",
                "temp_raw": temp_raw,
                "temp_c": round(temp_c, 2),
                "status": None,
            }
        )
    return zones


def _parse_dumpsys(text: str) -> dict[str, object]:
    """解析 dumpsys thermalservice：优先「Current temperatures from HAL」，退化到 Cached。"""
    status_match = _STATUS_RE.search(text)
    status_code = int(status_match.group(1)) if status_match else None

    cached: list[dict[str, object]] = []
    hal: list[dict[str, object]] = []
    mode: list[dict[str, object]] | None = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("Cached temperatures"):
            mode = cached
            continue
        if s.startswith("Current temperatures from HAL"):
            mode = hal
            continue
        if any(s.startswith(b) for b in _SECTION_BREAKS):
            mode = None
        match = _TEMP_RE.search(s)
        if match and mode is not None:
            mode.append(
                {
                    "name": match.group(3).strip(),
                    "type": int(match.group(2)),
                    "temp_c": round(float(match.group(1)), 2),
                    "status": int(match.group(4)),
                }
            )

    zones = hal or cached

    thresholds: dict[str, list[float]] = {}
    for line in text.splitlines():
        match = _THRESH_RE.search(line)
        if not match:
            continue
        values: list[float] = []
        for token in match.group(3).split(","):
            token = token.strip()
            if not token or token.lower() == "nan":
                continue
            try:
                values.append(float(token))
            except ValueError:
                pass
        thresholds[match.group(2).strip()] = values

    return {"status_code": status_code, "zones": zones, "thresholds": thresholds}


def _read_adb(adb: Path, serial: str | None, remote: list[str]) -> str:
    cmd = [str(adb)]
    if serial:
        cmd += ["-s", serial]
    cmd += remote
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"adb 失败: {' '.join(remote)} → {(proc.stderr or proc.stdout).strip()[:400]}"
        )
    return proc.stdout


def _split_sample(text: str) -> tuple[float | None, str]:
    left, _, right = text.partition(_MARK)
    return _boot_s(left), right


def _one_sample(adb: Path, serial: str | None, source: str) -> dict[str, object] | None:
    """取一个温度样本（带设备开机秒）。成功返回 sample dict；全失败返回 None。"""
    errors: list[str] = []
    if source in ("auto", "dumpsys"):
        try:
            boot_s, body = _split_sample(_read_adb(adb, serial, ["shell", _DUMPSYS_SH]))
            parsed = _parse_dumpsys(body)
            if parsed["zones"]:
                temps = [float(z["temp_c"]) for z in parsed["zones"]]
                return {
                    "source": "dumpsys thermalservice",
                    "boot_s": boot_s,
                    "status": parsed["status_code"],
                    "peak_c": max(temps) if temps else None,
                    "zones": parsed["zones"],
                    "thresholds": parsed["thresholds"],
                }
            errors.append("dumpsys 未解析到温度")
        except RuntimeError as exc:
            errors.append(str(exc))
    if source in ("auto", "sysfs"):
        try:
            boot_s, body = _split_sample(_read_adb(adb, serial, ["shell", _SYSFS_SH]))
            zones = _parse_sysfs(body)
            if zones:
                temps = [float(z["temp_c"]) for z in zones]
                return {
                    "source": "sysfs",
                    "boot_s": boot_s,
                    "status": None,
                    "peak_c": max(temps) if temps else None,
                    "zones": zones,
                    "thresholds": {},
                }
            errors.append("sysfs 未解析到温度（可能被 SELinux 拒绝）")
        except RuntimeError as exc:
            errors.append(str(exc))
    if errors:
        print(f"[warn] 样本采集失败: {'；'.join(errors)}", file=sys.stderr)
    return None


def _collect(
    adb: Path, serial: str | None, source: str, duration: float, interval: float
) -> list[dict[str, object]]:
    samples: list[dict[str, object]] = []
    if duration <= 0:
        sample = _one_sample(adb, serial, source)
        if sample is None:
            raise RuntimeError("未取得任何温度样本（dumpsys/sysfs 都不可用）")
        return [sample]
    start = time.monotonic()
    while True:
        sample = _one_sample(adb, serial, source)
        if sample is not None:
            samples.append(sample)
        elapsed = time.monotonic() - start
        if elapsed >= duration:
            break
        time.sleep(max(0.5, min(interval, duration - elapsed)))
    if not samples:
        raise RuntimeError("轮询期间未取得任何温度样本")
    return samples


def _ordered_zone_names(samples: list[dict[str, object]]) -> list[str]:
    names: list[str] = []
    for sample in samples:
        for zone in sample["zones"]:  # type: ignore[union-attr]
            name = str(zone["name"])
            if name not in names:
                names.append(name)
    return names


def _write_outputs(
    out_dir: Path, samples: list[dict[str, object]], *, device: str
) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    zone_names = _ordered_zone_names(samples)

    series_rows: list[dict[str, object]] = []
    csv_path = out_dir / "thermal_timeseries.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["boot_s", "thermal_status", "peak_c", *zone_names])
        for sample in samples:
            zones = sample["zones"]  # type: ignore[assignment]
            by_name = {str(z["name"]): float(z["temp_c"]) for z in zones}
            boot_s = sample.get("boot_s")
            status = sample.get("status")
            peak = sample.get("peak_c")
            writer.writerow(
                [
                    "" if boot_s is None else f"{float(boot_s):.3f}",
                    "" if status is None else int(status),  # type: ignore[arg-type]
                    "" if peak is None else f"{float(peak):.2f}",
                    *["" if by_name.get(n) is None else f"{by_name[n]:.2f}" for n in zone_names],
                ]
            )
            series_rows.append(
                {"boot_s": boot_s, "status": status, "peak_c": peak}
            )

    peaks = [float(s["peak_c"]) for s in samples if isinstance(s.get("peak_c"), (int, float))]
    global_peak = max(peaks) if peaks else None
    last = samples[-1]
    status_code = next(
        (s["status"] for s in reversed(samples) if s.get("status") is not None), None
    )
    thresholds: dict[str, list[float]] = {}
    for s in reversed(samples):
        if s.get("thresholds"):
            thresholds = s["thresholds"]  # type: ignore[assignment]
            break
    boots = [float(s["boot_s"]) for s in samples if isinstance(s.get("boot_s"), (int, float))]

    summary = {
        "source": last.get("source"),
        "device": device,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "thermal_status": status_code,
        "thermal_status_label": (
            STATUS_LABELS.get(status_code, "UNKNOWN") if status_code is not None else ""
        ),
        "zone_count": len(last.get("zones") or []),
        "peak_c": global_peak,
        "max_c": global_peak,
        "samples": len(samples),
        "boot_s_range": [min(boots), max(boots)] if boots else None,
        "zones": last.get("zones") or [],
        "thresholds": thresholds,
        "series": series_rows,
    }
    summary_path = out_dir / "thermal_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return csv_path, summary_path


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="采集设备温度作为热墙锚点（按 BOOTTIME 对齐，不依赖 PerfDog）")
    parser.add_argument("session_dir", nargs="?", type=Path, help="会话目录（写 thermal_timeseries.csv / thermal_summary.json）")
    parser.add_argument("--out", type=Path, default=None, help="输出目录（默认用 session_dir）")
    parser.add_argument("--adb", type=Path, default=DEFAULT_ADB, help="adb 路径")
    parser.add_argument("--serial", default=None, help="多设备时指定序列号")
    parser.add_argument("--source", choices=("auto", "dumpsys", "sysfs"), default="auto", help="温度来源（默认 auto）")
    parser.add_argument("--duration", type=float, default=0.0, help="轮询总时长秒（0=单次快照）")
    parser.add_argument("--interval", type=float, default=3.0, help="轮询间隔秒（默认 3s）")
    parser.add_argument("--from-file", type=Path, default=None, help="离线：从已保存文本解析（dumpsys 或 sysfs）")
    args = parser.parse_args(argv[1:])

    out_dir = args.out or args.session_dir
    if out_dir is None:
        print("需要 session_dir 或 --out", file=sys.stderr)
        return 2

    try:
        if args.from_file is not None:
            text = args.from_file.read_text(encoding="utf-8")
            boot_s, body = _split_sample(text)
            if "Temperature{" in body:
                parsed = _parse_dumpsys(body)
                temps = [float(z["temp_c"]) for z in parsed["zones"]]
                sample = {
                    "source": f"file:{args.from_file.name}（dumpsys）",
                    "boot_s": boot_s,
                    "status": parsed["status_code"],
                    "peak_c": max(temps) if temps else None,
                    "zones": parsed["zones"],
                    "thresholds": parsed["thresholds"],
                }
            else:
                zones = _parse_sysfs(body)
                temps = [float(z["temp_c"]) for z in zones]
                sample = {
                    "source": f"file:{args.from_file.name}（sysfs）",
                    "boot_s": boot_s,
                    "status": None,
                    "peak_c": max(temps) if temps else None,
                    "zones": zones,
                    "thresholds": {},
                }
            samples = [sample]
        else:
            if not args.adb.exists():
                print(f"adb 不存在: {args.adb}（用 --adb/--from-file 指定）", file=sys.stderr)
                return 1
            samples = _collect(args.adb, args.serial, args.source, args.duration, args.interval)
    except RuntimeError as exc:
        print(f"采集失败: {exc}", file=sys.stderr)
        return 1

    if not samples or not samples[-1].get("zones"):
        print("未解析到任何温度（dumpsys/sysfs 都不可用）", file=sys.stderr)
        return 1

    csv_path, summary_path = _write_outputs(out_dir, samples, device=args.serial or "")
    peaks = [float(s["peak_c"]) for s in samples if isinstance(s.get("peak_c"), (int, float))]
    peak_txt = f"{max(peaks):.1f}°C" if peaks else "n/a"
    print(
        f"samples={len(samples)} source={samples[-1].get('source')} "
        f"peak={peak_txt} → {summary_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
