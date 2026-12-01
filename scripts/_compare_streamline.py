import csv
import statistics
from pathlib import Path


def load(csv_path):
    lines = Path(csv_path).read_text(encoding="utf-8", errors="replace").splitlines()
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


def window_stats(header, rows, t0, t1):
    sel = [r for r in rows if t0 <= r[0] <= t1]
    out = {}
    for idx in range(1, len(header)):
        vals = [r[idx] for r in sel]
        out[header[idx]] = statistics.fmean(vals) if vals else 0.0
    return out


if __name__ == "__main__":
    b_header, b_rows = load(r"data\sessions\vivo_baseline_minions\streamline_timeline.csv")
    c_header, c_rows = load(r"data\sessions\vivo_current_minions\streamline_timeline.csv")
    if b_header != c_header:
        print("HEADER MISMATCH")
        print(b_header)
        print(c_header)
        raise SystemExit(1)
    print(f"baseline rows={len(b_rows)} span={b_rows[0][0]:.2f}..{b_rows[-1][0]:.2f}s")
    print(f"current  rows={len(c_rows)} span={c_rows[0][0]:.2f}..{c_rows[-1][0]:.2f}s")
    common_end = min(b_rows[-1][0], c_rows[-1][0])
    windows = [(0, min(10, common_end)), (0, common_end)]
    print(f"\n{'counter':52s} {'baseline':>12s} {'current':>12s} {'delta%':>9s}")
    for w in windows:
        bs = window_stats(b_header, b_rows, *w)
        cs = window_stats(c_header, c_rows, *w)
        print(f"\n-- window {w[0]:.0f}s-{w[1]:.0f}s --")
        for k in bs:
            b = bs[k]; c = cs[k]
            d = (c - b) / max(abs(b), 1e-9) * 100
            print(f"{k:52s} {b:12.2f} {c:12.2f} {d:+9.2f}%")
