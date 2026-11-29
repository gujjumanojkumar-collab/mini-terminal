"""Collect REAL data from free sources and publish it for the hosted site.

    python scripts/collect.py --stage full  --pull --publish     # laptop (Indian internet: every NSE feed)
    python scripts/collect.py --stage cloud --pull --publish     # GitHub Actions (what works from cloud IPs)
    python scripts/collect.py --stage full                       # just collect into data/collector.db

--pull     start from the last published snapshot (keeps history such as daily FII/DII,
           which NSE only serves for the latest day)
--publish  force-push snapshot.db + report.json as a single commit to the `data` branch.
           The Vercel site downloads that file every ~15 min; no redeploy, no repo bloat.

The collector uses its own database (data/collector.db), never your trading database:
trades, positions, Jarvis logs and pending orders are never published.
Edit config/watchlist.csv to change the stocks.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DB = ROOT / "data" / "collector.db"
OUT = ROOT / "data" / "publish"
DATA_BRANCH = "data"


class Capture(logging.Handler):
    """Collect WARNING+ messages per step, so the report shows which source was blocked."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.msgs: list[str] = []

    def emit(self, record):
        self.msgs.append(record.getMessage()[:300])


def git(*args, cwd=ROOT, check=True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)


def pull_snapshot(dest: Path) -> bool:
    """Fetch the last published snapshot from origin/data into `dest`."""
    if git("fetch", "--depth=1", "origin", f"{DATA_BRANCH}:refs/remotes/origin/{DATA_BRANCH}", check=False).returncode:
        print("no published snapshot yet; starting fresh")
        return False
    blob = subprocess.run(["git", "show", f"origin/{DATA_BRANCH}:snapshot.db"], cwd=ROOT, capture_output=True)
    if blob.returncode or not blob.stdout:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(blob.stdout)
    print(f"pulled published snapshot ({len(blob.stdout) / 1e6:.1f} MB)")
    return True


def publish(files: list[Path], message: str) -> None:
    """Replace the `data` branch with a single commit holding `files` (no history growth)."""
    tmp = Path(tempfile.mkdtemp(prefix="publish-"))
    try:
        git("worktree", "add", "--detach", str(tmp))
        git("checkout", "--orphan", f"{DATA_BRANCH}-tmp", cwd=tmp)
        git("rm", "-rf", "--quiet", ".", cwd=tmp, check=False)
        for f in files:
            shutil.copy(f, tmp / f.name)
        (tmp / "README.md").write_text("Data published by scripts/collect.py for the hosted site. Overwritten on every run.\n")
        git("add", "-A", cwd=tmp)
        git("-c", "user.name=mini-terminal collector", "-c", "user.email=collector@users.noreply.github.com",
            "commit", "-q", "-m", message, cwd=tmp)
        for attempt in range(4):
            r = git("push", "--force", "origin", f"HEAD:refs/heads/{DATA_BRANCH}", cwd=tmp, check=False)
            if r.returncode == 0:
                print(f"published to branch '{DATA_BRANCH}'")
                return
            time.sleep(2 ** (attempt + 1))
        raise RuntimeError(f"push failed: {r.stderr.strip()[:300]}")
    finally:
        git("worktree", "remove", "--force", str(tmp), check=False)
        git("branch", "-D", f"{DATA_BRANCH}-tmp", check=False)


def seed_watchlist(conn, path: Path) -> list[str]:
    from terminal import db

    syms = []
    with path.open() as f:
        for r in csv.DictReader(f):
            sym = r["symbol"].strip().upper()
            db.add_to_watchlist(conn, sym, r.get("exchange") or "NSE", name=r.get("name") or None,
                                bse_code=r.get("bse_code") or None, sector=r.get("sector") or None,
                                alert_days=int(r.get("alert_days") or 5))
            with db.tx(conn):  # keep names/codes current if the CSV changed
                conn.execute("UPDATE watchlist SET name=?, bse_code=?, sector=?, active=1 WHERE symbol=?",
                             (r.get("name") or None, r.get("bse_code") or None, r.get("sector") or None, sym))
            syms.append(sym)
    with db.tx(conn):
        conn.execute(f"UPDATE watchlist SET active=0 WHERE symbol NOT IN ({','.join('?' * len(syms))})", syms)
    return syms


def run(stage: str, pull: bool, do_publish: bool, watchlist: Path) -> dict:
    os.environ.setdefault("TERMINAL_DB", str(DB))
    os.environ.setdefault("TERMINAL_CACHE", str(ROOT / "data" / "cache"))
    os.environ["PUBLIC_READONLY"] = "0"
    if pull:
        pull_snapshot(DB)
    from agents import scanner
    from terminal import db, jobs
    from terminal.config import get_settings

    s = get_settings()
    conn = db.connect(s.db_path)
    syms = seed_watchlist(conn, watchlist)
    have_history = conn.execute("SELECT COUNT(*) FROM adj_bars").fetchone()[0] > 200 * len(syms) * 0.8
    fresh_eod = conn.execute("SELECT COUNT(*) FROM price_bars WHERE deliv_pct IS NOT NULL").fetchone()[0] < 10

    steps = [
        ("eod_delivery", "NSE archives: bhavcopy + delivery %", lambda: jobs.load_eod(s, conn, days=30 if fresh_eod else 6)),
        ("adjusted", "yfinance adjusted candles", lambda: jobs.load_adjusted(s, conn, years=1 if have_history else 3)),
        ("corporate_actions", "NSE corporate actions + board meetings", lambda: jobs.refresh_corporate_actions(s, conn)),
        ("filings", "NSE XBRL results + NSE/BSE PDFs", lambda: jobs.refresh_filings(s, conn, days_back=3)),
        ("institutional", "Bulk/block deals, FII/DII, insider", lambda: jobs.refresh_institutional(s, conn, days_back=5)),
        ("macro", "RBI / MoSPI", lambda: jobs.refresh_macro(s, conn)),
        ("sectors", "NSE all-indices file (sectors, P/E, P/B, yield)", lambda: jobs.load_index_closes(s, conn)),
        ("ipos", "NSE IPOs (open, upcoming, recently listed)", lambda: jobs.refresh_ipos(s, conn)),
        ("market_watch", "NSE NIFTY 500 market watch (API + imports/)", lambda: jobs.refresh_index_snapshot(s, conn)),
        ("summaries", "Jarvis 3-bullet filing summaries", lambda: scanner.summarise_pending(s, conn)),
    ]
    report = {"stage": stage, "collector": os.getenv("COLLECTOR_NAME") or ("github-actions" if os.getenv("GITHUB_ACTIONS") else "laptop"),
              "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "symbols": syms, "steps": []}
    root_log = logging.getLogger()
    for key, label, fn in steps:
        cap = Capture()
        root_log.addHandler(cap)
        t0 = time.time()
        try:
            result, error = fn(), None
        except Exception as e:  # noqa: BLE001 - one dead source must not stop the others
            result, error = None, f"{type(e).__name__}: {e}"[:300]
        finally:
            root_log.removeHandler(cap)
        n = sum(result.values()) if isinstance(result, dict) else (len(result) if isinstance(result, list) else result)
        status = "error" if error else ("ok" if (n or 0) > 0 and not cap.msgs else "partial" if (n or 0) > 0 else
                                        "blocked" if cap.msgs else "nothing new")
        report["steps"].append({"step": key, "source": label, "status": status, "result": result if not isinstance(result, list) else len(result),
                                "warnings": cap.msgs[:4], "error": error, "seconds": round(time.time() - t0, 1)})
        print(f"[{status:>11}] {label}: {result if error is None else error} ({time.time() - t0:.0f}s)"
              + (f"\n              first warning: {cap.msgs[0][:160]}" if cap.msgs else ""))

    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in
              ("price_bars", "adj_bars", "dividend_calendar", "filings", "deals", "fii_dii", "insider_trades", "macro", "index_snapshot", "index_daily", "ipos")}
    report["rows"] = counts
    report["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print("rows in collector DB:", counts)
    conn.close()

    from scripts.export_snapshot import export

    OUT.mkdir(parents=True, exist_ok=True)
    snap = export(str(DB), OUT / "snapshot.db", years=3, meta={
        "dataset": "live", "collected_at": report["finished_at"], "collector": report["collector"],
        "collect_report": json.dumps(report)})
    (OUT / "report.json").write_text(json.dumps(report, indent=2, default=str))
    print(f"snapshot: {snap} ({snap.stat().st_size / 1e6:.2f} MB)")
    ok = sum(st["status"] in ("ok", "partial") for st in report["steps"])
    if do_publish and ok == 0:
        print("NOT publishing: every source failed, keeping the previously published data")
    elif do_publish:
        publish([snap, OUT / "report.json"], f"Data {report['finished_at'][:16]} by {report['collector']} "
                                              f"({ok}/{len(report['steps'])} sources ok)")
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", choices=["cloud", "full"], default="full")
    ap.add_argument("--pull", action="store_true")
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--watchlist", default=str(ROOT / "config" / "watchlist.csv"))
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    rep = run(a.stage, a.pull, a.publish, Path(a.watchlist))
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write("## Data collection\n\n| Source | Status | Result | Seconds | First warning |\n|---|---|---|---|---|\n")
            for st in rep["steps"]:
                w = (st["error"] or (st["warnings"][0] if st["warnings"] else "")).replace("|", "/")[:140]
                f.write(f"| {st['source']} | {st['status']} | {st['result']} | {st['seconds']} | {w} |\n")
            f.write(f"\nRows: `{rep['rows']}`\n")
    if not any(st["status"] in ("ok", "partial") for st in rep["steps"]):
        sys.exit("every source failed")


if __name__ == "__main__":
    main()
