"""Ingestion jobs. Each can be run by the scheduler, the API, or from the shell:
    python -m terminal.jobs actions | filings | alerts | prices [days]
"""
from __future__ import annotations

import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from . import alerts, db
from .config import get_settings
from .parsing import filing_parser
from .sources import bhavcopy
from .sources.nse_bse import BSEClient, NSEClient, dividend_yield_pct

log = logging.getLogger("jobs")


def refresh_corporate_actions(settings=None, conn=None, days_ahead: int = 60) -> int:
    s = settings or get_settings()
    conn = conn or db.connect(s.db_path)
    nse = NSEClient(cache_dir=s.cache_dir)
    frm, to = date.today() - timedelta(days=7), date.today() + timedelta(days=days_ahead)
    events = nse.corporate_actions(frm, to) + nse.board_meetings(frm, to)
    n = 0
    for e in events:
        row = e.as_row()
        if e.event_type == "DIVIDEND" and e.ex_date:
            row["yield_at_ex_pct"] = dividend_yield_pct(e.amount_per_share, db.close_before(conn, e.symbol, row["ex_date"]))
        n += bool(db.insert(conn, "dividend_calendar", row, or_ignore=True))
    log.info("corporate actions: %d fetched, %d new", len(events), n)
    return n


def refresh_filings(settings=None, conn=None, days_back: int = 2, watch_only: bool = True) -> int:
    """Fetch new NSE + BSE results/board-outcome PDFs for watchlist symbols and parse them."""
    s = settings or get_settings()
    conn = conn or db.connect(s.db_path)
    wl = db.watchlist(conn)
    watch = {w["symbol"] for w in wl}
    bse_map = {w["bse_code"]: w["symbol"] for w in wl if w.get("bse_code")}
    frm, to = date.today() - timedelta(days=days_back), date.today()

    refs = []
    try:
        refs += NSEClient(cache_dir=s.cache_dir, cache_ttl=600).announcements(frm, to)
    except Exception as e:
        log.warning("NSE announcements failed: %s", e)
    try:
        for r in BSEClient(cache_dir=s.cache_dir, cache_ttl=600).announcements(frm, to, category="Result"):
            r.symbol = bse_map.get(r.bse_code or "", r.symbol)
            refs.append(r)
    except Exception as e:
        log.warning("BSE announcements failed: %s", e)

    refs = [r for r in refs if r.category in ("RESULTS", "BOARD_OUTCOME")]
    if watch_only:
        refs = [r for r in refs if r.symbol in watch]
    known = {r["pdf_url"] for r in db.rows(conn, "SELECT pdf_url FROM filings")}
    client = NSEClient(cache_dir=s.cache_dir)
    n = 0
    for ref in refs:
        if ref.pdf_url in known:
            continue
        dest = Path(s.pdf_dir) / f"{ref.source}_{ref.symbol}_{ref.filed_at:%Y%m%d%H%M}.pdf"
        row = dict(
            symbol=ref.symbol, source=ref.source, category=ref.category, subject=ref.subject,
            filed_at=ref.filed_at.isoformat(timespec="seconds"), pdf_url=ref.pdf_url,
        )
        try:
            pdf = client.download(ref.pdf_url, dest).read_bytes()
            row.update(filing_parser.analyse_pdf(pdf, use_llm=s.use_llm, llm_model=s.llm_model))
        except Exception as e:
            row.update(summary=f"Parse failed: {e}", parse_method="failed", parse_confidence=0)
        if db.insert(conn, "filings", row, or_ignore=True):
            n += 1
            flags = row.get("red_flags") or []
            alerts.send(s, f"📄 {ref.symbol} {ref.category}: {row.get('summary')}" + (f"\n⚠ {', '.join(f['flag'] for f in flags)}" if flags else ""))
    log.info("filings: %d candidates, %d new", len(refs), n)
    return n


def daily_alerts(settings=None, conn=None) -> list[str]:
    s = settings or get_settings()
    conn = conn or db.connect(s.db_path)
    wl = {w["symbol"]: w["alert_days"] for w in db.watchlist(conn)}
    if not wl:
        return []
    horizon = max(wl.values())
    msgs = []
    for e in db.upcoming_events(conn, days=horizon, symbols=set(wl)):
        key = e["ex_date"] or e["meeting_date"]
        days_left = (date.fromisoformat(key) - date.today()).days
        if days_left > wl[e["symbol"]] or e["alerted_at"]:
            continue
        amt = f" ₹{e['amount_per_share']:g}/sh" if e["amount_per_share"] else ""
        yld = f" (~{e['yield_at_ex_pct']:.2f}% yield)" if e["yield_at_ex_pct"] else ""
        label = "ex-date" if e["ex_date"] else "board meeting"
        msgs.append(f"{e['symbol']}: {e['event_type']}{amt}{yld} — {label} {key} (T-{days_left})")
        with db.tx(conn):
            conn.execute("UPDATE dividend_calendar SET alerted_at=? WHERE id=?", (datetime.now().isoformat(), e["id"]))
    if msgs:
        alerts.send(s, "📅 Upcoming corporate actions\n" + "\n".join(msgs))
    return msgs


def load_prices(settings=None, conn=None, days: int = 5) -> int:
    """Download the last `days` calendar days of NSE bhavcopy for watchlist symbols."""
    s = settings or get_settings()
    conn = conn or db.connect(s.db_path)
    watch = db.watch_symbols(conn) or None
    df = bhavcopy.fetch_range(date.today() - timedelta(days=days), date.today(), watch)
    return db.upsert_bars(conn, df)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    arg = int(sys.argv[2]) if len(sys.argv) > 2 else None
    if cmd == "actions":
        print(refresh_corporate_actions())
    elif cmd == "filings":
        print(refresh_filings())
    elif cmd == "alerts":
        print("\n".join(daily_alerts()) or "nothing due")
    elif cmd == "prices":
        print(load_prices(days=arg or 5))
    else:
        print(__doc__)
