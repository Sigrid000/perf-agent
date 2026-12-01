import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(r"D:\perf-agent-mvp\data\sessions\vivo_baseline_minions")
APC = ROOT / "gpuout.apc"


def show_tree(limit=40):
    print("== session files ==")
    n = 0
    for p in sorted(ROOT.rglob("*")):
        if p.is_file():
            print(f"{p.relative_to(ROOT)}  {p.stat().st_size}")
            n += 1
            if n >= limit:
                print("... (truncated)")
                return


def dump_sqlite(db_path: Path):
    print(f"\n== sqlite: {db_path} ==")
    if not db_path.exists():
        print("missing")
        return
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cur = con.cursor()
        tables = [r[0] for r in cur.execute("select name from sqlite_master where type='table'")]
        print("tables:", tables)
        for t in tables:
            try:
                cnt = cur.execute(f"select count(*) from '{t}'").fetchone()[0]
            except Exception as exc:
                cnt = f"err:{exc}"
            print(f"\n-- table {t} rows={cnt}")
            try:
                cols = [d[0] for d in cur.execute(f"select * from '{t}' limit 1").description]
                print("   cols:", cols)
                for row in cur.execute(f"select * from '{t}' limit 8"):
                    print("   ", row)
            except Exception as exc:
                print("   read err:", exc)
        con.close()
    except Exception as exc:
        print("not sqlite / error:", exc)


def list_counters():
    print("\n== report counters ==")
    base = APC / "report" / "timeline" / "counters"
    if not base.exists():
        print("no counters dir")
        return
    names = sorted(p.name for p in base.iterdir() if p.is_dir())
    print(f"count={len(names)}")
    for nm in names[:80]:
        print("  ", nm)


if __name__ == "__main__":
    show_tree()
    list_counters()
    dump_sqlite(APC / "report-new" / "samples" / "data.db")
