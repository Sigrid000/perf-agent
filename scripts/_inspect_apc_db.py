import sqlite3
import sys
from pathlib import Path

apc = Path(r"D:\perf-agent-mvp\data\sessions\vivo_baseline_minions\gpuout.apc")
dbs = [apc / "db" / "data.db", apc / "report-new" / "samples" / "data.db"]

for db in dbs:
    print("=" * 70)
    print("DB:", db, "exists=", db.exists())
    if not db.exists():
        continue
    con = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
    cur = con.cursor()
    tabs = [r[0] for r in cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    print("tables:", tabs)
    for t in tabs:
        try:
            n = cur.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        except Exception as exc:
            n = f"err:{exc}"
        cols = [c[1] for c in cur.execute(f'PRAGMA table_info("{t}")')]
        print(f"  - {t}: rows={n} cols={cols}")
    con.close()
