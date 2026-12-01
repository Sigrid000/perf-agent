import csv
import statistics
from pathlib import Path

CSV = Path(r"D:\perf-agent-mvp\data\sessions\vivo_minions_paired\streamline_timeline.csv")


def load():
    lines = CSV.read_text(encoding="utf-8", errors="replace").splitlines()
    hdr_i = next(i for i, l in enumerate(lines) if l.startswith("Index (s)"))
    header = lines[hdr_i].split(",")
    rows = []
    for line in lines[hdr_i + 1:]:
        parts = line.split(",")
        if len(parts) != len(header):
            continue
        try:
            rows.append([float(x) for x in parts])
        except ValueError:
            continue
    return header, rows


def stats(header, rows, t0, t1):
    sel = [r for r in rows if t0 <= r[0] <= t1]
    print(f"\n--- window {t0}-{t1}s  samples={len(sel)} ---")
    for idx in range(1, len(header)):
        vals = [r[idx] for r in sel]
        if not vals:
            continue
        mean = statistics.fmean(vals)
        mx = max(vals)
        p95 = sorted(vals)[int(len(vals) * 0.95) - 1]
        print(f"{header[idx][:52]:52s} mean={mean:12.2f} p95={p95:12.2f} max={mx:12.2f}")


if __name__ == "__main__":
    header, rows = load()
    print("columns:")
    for i, h in enumerate(header):
        print(f"  [{i}] {h}")
    print(f"\nrows={len(rows)} span={rows[0][0]:.2f}..{rows[-1][0]:.2f}s")
    stats(header, rows, 0, 1e9)
    stats(header, rows, 0, 10)
    stats(header, rows, 60, 90)
    stats(header, rows, 90, 121)
    print("\nsampled rows at 20s intervals:")
    for t in (0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 119):
        r = min(rows, key=lambda x: abs(x[0] - t))
        print(f"t={r[0]:6.2f}s " + " ".join(f"{v:10.1f}" for v in r[1:]))
