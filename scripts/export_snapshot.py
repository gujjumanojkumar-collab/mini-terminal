"""Copy your local database (watchlist data only, no trades/positions) to web/snapshot.db,
so the hosted Vercel site shows your real free-source data instead of demo data.

    python scripts/export_snapshot.py [--years 3]
    git add web/snapshot.db && git commit -m "Refresh snapshot" && git push   # Vercel redeploys
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from terminal import db  # noqa: E402
from terminal.config import ROOT, get_settings  # noqa: E402

PRIVATE = ("trade_log", "positions", "fetch_log", "pending_orders", "gtt_entries", "agent_log")  # never published


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=int, default=3)
    ap.add_argument("--out", default=str(ROOT / "web" / "snapshot.db"))
    a = ap.parse_args()
    s = get_settings()
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    src = sqlite3.connect(s.db_path)
    src.backup(dst := sqlite3.connect(out))
    since = (date.today() - timedelta(days=365 * a.years)).isoformat()
    watch = [r[0] for r in dst.execute("SELECT symbol FROM watchlist WHERE active=1")]
    qs = ",".join("?" * len(watch)) or "''"
    with dst:
        for t in PRIVATE:
            if dst.execute("SELECT 1 FROM sqlite_master WHERE name=?", (t,)).fetchone():
                dst.execute(f"DELETE FROM {t}")
        for t in ("price_bars", "adj_bars"):
            dst.execute(f"DELETE FROM {t} WHERE date < ? OR symbol NOT IN ({qs})", (since, *watch))
        dst.execute("INSERT OR REPLACE INTO meta VALUES ('dataset', 'snapshot')")
        dst.execute("INSERT OR REPLACE INTO meta VALUES ('generated_at', ?)", (datetime.now().isoformat(timespec="seconds"),))
    dst.execute("PRAGMA journal_mode=DELETE")
    dst.execute("VACUUM")
    dst.close()
    print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB) for {len(watch)} symbols")


if __name__ == "__main__":
    db.connect(get_settings().db_path).close()  # make sure the source DB has the current schema
    main()
