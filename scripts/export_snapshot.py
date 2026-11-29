"""Copy your local database (watchlist data only, no trades/positions) to web/snapshot.db,
so the hosted Vercel site shows your real free-source data instead of demo data.

    python scripts/export_snapshot.py [--years 3]
    git add web/snapshot.db && git commit -m "Refresh snapshot" && git push   # Vercel redeploys
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from terminal import db  # noqa: E402
from terminal.config import ROOT, get_settings  # noqa: E402

PRIVATE = ("trade_log", "positions", "fetch_log", "pending_orders", "gtt_entries", "agent_log")  # never published


def export(src_path: str, out_path: str | Path, years: int = 3, meta: dict | None = None) -> Path:
    """Copy src -> out with private tables emptied and price history trimmed to `years`."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    src = sqlite3.connect(src_path)
    src.backup(dst := sqlite3.connect(out))
    src.close()
    since = (date.today() - timedelta(days=365 * years)).isoformat()
    watch = [r[0] for r in dst.execute("SELECT symbol FROM watchlist WHERE active=1")]
    qs = ",".join("?" * len(watch)) or "''"
    with dst:
        for t in PRIVATE:
            if dst.execute("SELECT 1 FROM sqlite_master WHERE name=?", (t,)).fetchone():
                dst.execute(f"DELETE FROM {t}")
        for t in ("price_bars", "adj_bars"):
            dst.execute(f"DELETE FROM {t} WHERE date < ? OR symbol NOT IN ({qs})", (since, *watch))
        if dst.execute("SELECT 1 FROM sqlite_master WHERE name='index_snapshot'").fetchone():
            # ~500 rows/day per index: keep the last 60 days so the published file stays small
            dst.execute("DELETE FROM index_snapshot WHERE trade_date < ?", ((date.today() - timedelta(days=60)).isoformat(),))
        for k, v in ({"dataset": "snapshot", "generated_at": datetime.now().isoformat(timespec="seconds")} | (meta or {})).items():
            dst.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (k, v if isinstance(v, str) else json.dumps(v)))
    dst.execute("PRAGMA journal_mode=DELETE")
    dst.execute("VACUUM")
    dst.close()
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=int, default=3)
    ap.add_argument("--out", default=str(ROOT / "web" / "snapshot.db"))
    a = ap.parse_args()
    out = export(get_settings().db_path, a.out, a.years)
    n = sqlite3.connect(out).execute("SELECT COUNT(*) FROM watchlist WHERE active=1").fetchone()[0]
    print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB) for {n} symbols")


if __name__ == "__main__":
    db.connect(get_settings().db_path).close()  # make sure the source DB has the current schema
    main()
