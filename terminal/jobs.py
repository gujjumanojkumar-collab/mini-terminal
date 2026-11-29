"""Ingestion jobs. Every external call goes through data_adapters.Registry (free sources only).

Run by the scheduler, the API, or the shell:
    python -m terminal.jobs eod [days]        # NSE bhavcopy + delivery %
    python -m terminal.jobs adjusted [years]  # yfinance adjusted history for the watchlist
    python -m terminal.jobs actions           # corporate actions + board meetings
    python -m terminal.jobs filings           # XBRL financials, then PDFs for board outcomes
    python -m terminal.jobs postmarket        # EOD + bulk/block + FII/DII + insider (after 18:00 IST)
    python -m terminal.jobs macro
    python -m terminal.jobs market            # NIFTY 500 snapshot (API) + imports/marketwatch/*.csv
    python -m terminal.jobs alerts
    python -m terminal.jobs sources           # show adapter chains
"""
from __future__ import annotations

import logging
import sys
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

import pandas as pd

from data_adapters import AdapterError, NotAvailable, Registry
from data_adapters.adjust import action_factor, adjust_prices
from data_adapters.nse_corporate import dividend_yield_pct

from . import alerts, db
from .config import get_settings

log = logging.getLogger("jobs")


@lru_cache(maxsize=4)
def _registry(cache_dir: str, db_path: str, macro_csv: str) -> Registry:
    return Registry.from_env(cache_dir, db_path, manual_macro_csv=macro_csv)


def registry(s=None) -> Registry:
    s = s or get_settings()
    return _registry(s.cache_dir, s.db_path, s.macro_csv)


class Breaker:
    """Stop hammering a source after `limit` consecutive hard failures (blocked IP, site down)."""

    def __init__(self, name: str, limit: int = 2):
        self.name, self.limit, self.fails = name, limit, 0

    @property
    def open(self) -> bool:
        return self.fails >= self.limit

    def ok(self) -> None:
        self.fails = 0

    def fail(self, err) -> None:
        self.fails += 1
        if self.open:
            log.warning("%s: %d consecutive failures, skipping the rest of this run (%s)", self.name, self.fails, err)


def _ctx(settings, conn):
    s = settings or get_settings()
    return s, (conn or db.connect(s.db_path)), registry(s)


# ----------------------------------------------------------------------------- prices
def load_eod(settings=None, conn=None, days: int = 5, symbols: set[str] | None = None) -> int:
    """NSE sec_bhavdata_full (OHLCV + delivery %). Stores watchlist symbols only, unless STORE_ALL_EOD=1."""
    s, conn, reg = _ctx(settings, conn)
    keep = symbols if symbols is not None else (None if s.store_all_eod else (db.watch_symbols(conn) or None))
    n, d, br = 0, date.today() - timedelta(days=days), Breaker("NSE archives")
    while d <= date.today() and not br.open:
        try:
            df = reg.call("eod_prices", "eod", d)
            _store_latest_close(conn, df)  # every listed stock, for dividend yields on any company
            if keep:
                df = df[df["symbol"].isin(keep)]
            n += db.upsert_bars(conn, df, "price_bars")
            br.ok()
        except NotAvailable as e:
            log.info("eod %s: %s", d, e)
        except AdapterError as e:
            log.warning("eod %s failed: %s", d, e)
            br.fail(e)
        d += timedelta(days=1)
    return n


def _store_latest_close(conn, df) -> None:
    if df is None or df.empty:
        return
    recs = [(r.symbol, str(r.date)[:10], float(r.close)) for r in df.itertuples(index=False) if r.close == r.close]
    with db.tx(conn):  # only move forward in time
        conn.executemany("INSERT INTO latest_close VALUES (?,?,?) ON CONFLICT(symbol) DO UPDATE SET date=excluded.date, "
                         "close=excluded.close WHERE excluded.date >= latest_close.date", recs)


def load_adjusted(settings=None, conn=None, years: int = 5) -> dict:
    """Adjusted daily history per watchlist symbol. yfinance first; if it fails, adjust the
    raw NSE bars locally for splits/bonuses found in the corporate-action table."""
    s, conn, reg = _ctx(settings, conn)
    start = date.today() - timedelta(days=365 * years)
    out, br = {}, Breaker("yfinance")
    for w in db.watchlist(conn):
        sym = w["symbol"]
        if br.open:
            out[sym] = _local_adjust(conn, sym)
            continue
        try:
            df = reg.call("adjusted_prices", "adjusted_daily", sym, start, None, w["exchange"])
            out[sym] = db.upsert_bars(conn, df, "adj_bars")
            br.ok()
        except (AdapterError, NotAvailable) as e:
            log.warning("adjusted %s via yfinance failed (%s); using local split/bonus adjustment", sym, e)
            if isinstance(e, AdapterError) and not isinstance(e, NotAvailable):
                br.fail(e)
            out[sym] = _local_adjust(conn, sym)
    return out


def _local_adjust(conn, sym: str) -> int:
    raw = db.get_bars(conn, sym, adjusted=False)
    if raw.empty:
        return 0
    acts = db.rows(conn, "SELECT ex_date, purpose FROM dividend_calendar WHERE symbol=? AND event_type IN ('SPLIT','BONUS') "
                         "AND ex_date IS NOT NULL", (sym,))
    factors = [(date.fromisoformat(a["ex_date"]), action_factor(a["purpose"])) for a in acts]
    adj = adjust_prices(raw, [f for f in factors if f[1]]).reset_index()
    adj["symbol"], adj["source"] = sym, "nse_local_adjusted"
    return db.upsert_bars(conn, adj, "adj_bars")


# ----------------------------------------------------------------------------- corporate actions
def refresh_corporate_actions(settings=None, conn=None, days_ahead: int = 60) -> int:
    s, conn, reg = _ctx(settings, conn)
    frm, to = date.today() - timedelta(days=7), date.today() + timedelta(days=days_ahead)
    events = []
    for cap, method in (("corporate_actions", "corporate_actions"), ("board_meetings", "board_meetings")):
        try:
            events += reg.call(cap, method, frm, to)
        except (AdapterError, NotAvailable) as e:
            log.warning("%s failed: %s", cap, e)
    n = 0
    for e in events:
        row = e.as_row()
        if e.event_type == "DIVIDEND" and e.ex_date:
            row["yield_at_ex_pct"] = dividend_yield_pct(e.amount_per_share, db.close_before(conn, e.symbol, row["ex_date"]))
        n += bool(db.insert(conn, "dividend_calendar", row, or_ignore=True))
    log.info("corporate actions: %d fetched, %d new", len(events), n)
    return n


# ----------------------------------------------------------------------------- filings
def _growth(cur, prev):
    return round(100 * (cur - prev) / abs(prev), 2) if cur is not None and prev not in (None, 0) else None


def _with_growth(conn, row: dict) -> dict:
    """YoY/QoQ from earlier filings of the same company & basis already in the DB."""
    if not row.get("period_end"):
        return row
    pe = date.fromisoformat(row["period_end"])
    for label, back in (("yoy", 365), ("qoq", 91)):
        target = pe - timedelta(days=back)
        prev = db.rows(conn, """SELECT revenue_cr, pat_cr FROM filings WHERE symbol=? AND period_end BETWEEN ? AND ?
                                AND COALESCE(consolidated,-1)=COALESCE(?,-1) AND revenue_cr IS NOT NULL
                                ORDER BY period_end DESC LIMIT 1""",
                       (row["symbol"], (target - timedelta(days=10)).isoformat(), (target + timedelta(days=10)).isoformat(),
                        row.get("consolidated")))
        if prev:
            for metric in ("revenue", "pat"):
                k = f"{metric}_{label}_pct"
                if row.get(k) is None:
                    row[k] = _growth(row.get(f"{metric}_cr"), prev[0][f"{metric}_cr"])
    return row


def refresh_xbrl(settings=None, conn=None, per_symbol: int = 6) -> int:
    """Exact financials from XBRL for each watchlist symbol (oldest first, so YoY can be computed)."""
    s, conn, reg = _ctx(settings, conn)
    known = {r["pdf_url"] for r in db.rows(conn, "SELECT pdf_url FROM filings")}
    n, br = 0, Breaker("NSE XBRL list")
    for sym in sorted(db.watch_symbols(conn)):
        if br.open:
            break
        try:
            # NB: a from/to date range makes NSE return 0 rows; this list stops at Dec 2024 (pre "integrated filing"),
            # so newer quarters come from results-comparision (refresh_results_cmp)
            listings = reg.call("financials", "list_results", sym)
            br.ok()
        except (AdapterError, NotAvailable) as e:
            log.warning("XBRL list %s failed: %s", sym, e)
            br.fail(e)
            continue
        listings = sorted(listings, key=lambda x: x.period_end or date.min)[-per_symbol:]
        for li in listings:
            if li.xbrl_url in known:
                continue
            try:
                x = reg.call("financials", "fetch", li)
            except (AdapterError, NotAvailable) as e:
                log.warning("XBRL %s failed: %s", li.xbrl_url, e)
                continue
            m = x.metrics_cr
            flags = [{"flag": "Exceptional items in P&L", "snippet": f"₹{m['exceptional']:,.2f} cr (XBRL)"}] if m.get("exceptional") else []
            row = _with_growth(conn, dict(
                symbol=sym, source="NSE", category="RESULTS",
                subject=f"Financial results {x.period_start} to {x.period_end} ({'consolidated' if x.consolidated else 'standalone'})",
                filed_at=(li.filed_at or datetime.now()).isoformat(timespec="seconds"), pdf_url=li.xbrl_url,
                period_end=x.period_end.isoformat() if x.period_end else None, consolidated=x.consolidated, unit="crore",
                revenue_cr=m.get("revenue"), ebitda_cr=m.get("ebitda"), opm_pct=x.opm_pct, pat_cr=m.get("pat"),
                eps=m.get("eps"), red_flags=flags, parse_method="xbrl", parse_confidence=1.0 if x.ok else 0.3,
            ))
            row["summary"] = _summary(row)
            if db.insert(conn, "filings", row, or_ignore=True):
                n += 1
                if li.filed_at and li.filed_at.date() >= date.today() - timedelta(days=2):
                    alerts.send(s, f"📊 {sym} results (XBRL): {row['summary']}")
    return n


def _summary(r: dict) -> str:
    bits = []
    if r.get("revenue_cr") is not None:
        bits.append(f"Rev ₹{r['revenue_cr']:,.0f} cr" + (f" ({r['revenue_yoy_pct']:+.1f}% YoY)" if r.get("revenue_yoy_pct") is not None else ""))
    if r.get("opm_pct") is not None:
        bits.append(f"OPM {r['opm_pct']:.1f}%")
    if r.get("pat_cr") is not None:
        bits.append(f"PAT ₹{r['pat_cr']:,.0f} cr" + (f" ({r['pat_yoy_pct']:+.1f}% YoY)" if r.get("pat_yoy_pct") is not None else ""))
    if r.get("red_flags"):
        bits.append(f"⚠ {len(r['red_flags'])} flag(s)")
    return " · ".join(bits) or "No figures"


def refresh_filings(settings=None, conn=None, days_back: int = 2, watch_only: bool = True) -> int:
    """XBRL first (exact numbers), then board-outcome / results PDFs for commentary and red flags."""
    s, conn, reg = _ctx(settings, conn)
    n = refresh_xbrl(s, conn)
    from .parsing import filing_parser  # heavy import (pdfplumber) only when needed

    wl = db.watchlist(conn)
    watch = {w["symbol"] for w in wl}
    bse_map = {w["bse_code"]: w["symbol"] for w in wl if w.get("bse_code")}
    frm, to = date.today() - timedelta(days=days_back), date.today()
    refs = []
    for name in reg.chains["announcements"]:
        try:
            a = reg.get(name)
            got = a.announcements(frm, to) if name != "bse" else a.announcements(frm, to, category="Result")
            for r in got:
                if r.source == "BSE":
                    r.symbol = bse_map.get(r.bse_code or "", r.symbol)
            refs += got
        except (AdapterError, NotAvailable) as e:
            log.warning("announcements via %s failed: %s", name, e)
    refs = [r for r in refs if r.category in ("RESULTS", "BOARD_OUTCOME") and (not watch_only or r.symbol in watch)]
    known = {r["pdf_url"] for r in db.rows(conn, "SELECT pdf_url FROM filings")}
    http = reg.get("nse_archives").http
    for ref in refs:
        if ref.pdf_url in known:
            continue
        row = dict(symbol=ref.symbol, source=ref.source, category=ref.category, subject=ref.subject,
                   filed_at=ref.filed_at.isoformat(timespec="seconds"), pdf_url=ref.pdf_url)
        try:
            dest = Path(s.pdf_dir) / f"{ref.source}_{ref.symbol}_{ref.filed_at:%Y%m%d%H%M}.pdf"
            if not dest.exists():
                dest.write_bytes(http.get(ref.pdf_url).content)
            row.update(filing_parser.analyse_pdf(dest.read_bytes(), use_llm=s.use_llm, llm_model=s.llm_model))
        except Exception as e:  # noqa: BLE001 - one bad PDF must not stop the job
            row.update(summary=f"Parse failed: {e}", parse_method="failed", parse_confidence=0)
        if db.insert(conn, "filings", row, or_ignore=True):
            n += 1
            flags = row.get("red_flags") or []
            alerts.send(s, f"📄 {ref.symbol} {ref.category}: {row.get('summary')}"
                        + (f"\n⚠ {', '.join(f['flag'] for f in flags)}" if flags else ""))
    return n


# ----------------------------------------------------------------------------- institutional / insider
def refresh_institutional(settings=None, conn=None, days_back: int = 3) -> dict:
    s, conn, reg = _ctx(settings, conn)
    out = {"deals": 0, "fii_dii": 0, "insider": 0}
    try:
        deals = reg.call("bulk_block_deals", "deals_today")
        deals = deals.dropna(subset=["deal_date"])
        for r in deals.to_dict("records"):
            r["deal_date"] = r["deal_date"].isoformat()
            r["qty"] = r["qty"] or 0
            out["deals"] += bool(db.insert(conn, "deals", r, or_ignore=True))
    except (AdapterError, NotAvailable) as e:
        log.warning("deals failed: %s", e)
    try:
        for r in reg.call("fii_dii", "fii_dii"):
            if r["trade_date"]:
                r["trade_date"] = r["trade_date"].isoformat()
                with db.tx(conn):
                    conn.execute("INSERT OR REPLACE INTO fii_dii VALUES (?,?,?,?,?,?)", tuple(r.values()))
                out["fii_dii"] += 1
    except (AdapterError, NotAvailable) as e:
        log.warning("fii/dii failed: %s", e)
    try:
        for r in reg.call("insider_trades", "insider_trades", date.today() - timedelta(days=days_back), date.today()):
            for k in ("txn_from", "txn_to"):
                r[k] = r[k].isoformat() if r[k] else None
            out["insider"] += bool(db.insert(conn, "insider_trades", r, or_ignore=True))
    except (AdapterError, NotAvailable) as e:
        log.warning("insider failed: %s", e)
    log.info("institutional: %s", out)
    return out


def _store_index_rows(conn, rows: list[dict]) -> int:
    if not rows:
        return 0
    cols = list(rows[0].keys())
    with db.tx(conn):
        conn.executemany(f"INSERT OR REPLACE INTO index_snapshot({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                         [tuple(r[c] for c in cols) for r in rows])
    return len(rows)


def import_marketwatch_files(settings=None, conn=None, folder: str | Path | None = None) -> dict:
    """Load NSE Market Watch CSVs you downloaded yourself (imports/marketwatch/*.csv)."""
    from data_adapters.nse_marketwatch import load_file

    s = settings or get_settings()
    conn = conn or db.connect(s.db_path)
    folder = Path(folder or Path(__file__).resolve().parent.parent / "imports" / "marketwatch")
    out = {}
    for f in sorted(folder.glob("*.csv")):
        try:
            out[f.name] = _store_index_rows(conn, load_file(f))
        except (ValueError, KeyError) as e:
            log.warning("market watch file %s skipped: %s", f.name, e)
    return out


def refresh_index_snapshot(settings=None, conn=None, indices=("NIFTY 500",)) -> dict:
    """Today's constituents from the NSE API, plus any manual CSVs in imports/marketwatch/."""
    s, conn, reg = _ctx(settings, conn)
    out = {"files": sum(import_marketwatch_files(s, conn).values())}
    for idx in indices:
        try:
            out[idx] = _store_index_rows(conn, reg.call("index_snapshot", "index_snapshot", idx))
        except (AdapterError, NotAvailable) as e:
            # NSE retired /api/equity-stockIndices (404): rebuild the snapshot from the bhavcopy instead
            log.info("index API unavailable for %s (%s); rebuilding from bhavcopy", idx, e)
            try:
                out[idx] = _store_index_rows(conn, _index_from_bhavcopy(conn, reg, idx))
            except (AdapterError, NotAvailable, ValueError) as e2:
                log.warning("index snapshot %s failed: %s", idx, e2)
                out[idx] = 0
    return out


def _index_from_bhavcopy(conn, reg, idx: str) -> list[dict]:
    from data_adapters.nse_marketwatch import IND_CLOSE_URL, INDEX_LISTS, build_from_bhavcopy, parse_constituents, parse_ind_close

    d, eod = date.today(), None
    for _ in range(8):  # latest trading day with a bhavcopy (already cached by load_eod)
        try:
            eod = reg.call("eod_prices", "eod", d)
            break
        except (NotAvailable, AdapterError):
            d -= timedelta(days=1)
    if eod is None:
        raise NotAvailable("no recent bhavcopy")
    have = conn.execute("SELECT source FROM index_snapshot WHERE index_name=? AND trade_date=? AND is_index=0 LIMIT 1",
                        (idx, d.isoformat())).fetchone()
    if have and have[0] != "nse_bhavcopy":
        log.info("%s %s already loaded from %s; not overwriting with a rebuild", idx, d, have[0])
        return []
    http = reg.get("nse_archives").http
    members = []
    if idx in INDEX_LISTS:
        try:
            members = parse_constituents(http.get(INDEX_LISTS[idx]).content)
        except (AdapterError, NotAvailable, ValueError) as e:
            log.info("constituent list download failed (%s); using the last stored snapshot", e)
    if not members:
        members = [r[0] for r in conn.execute(
            "SELECT symbol FROM index_snapshot WHERE index_name=? AND is_index=0 AND trade_date="
            "(SELECT MAX(trade_date) FROM index_snapshot WHERE index_name=?)", (idx, idx))]
    if not members:
        raise NotAvailable(f"don't know the members of {idx} yet (add a Market Watch CSV to imports/marketwatch/)")
    index_row = None
    try:
        index_row = parse_ind_close(http.get(IND_CLOSE_URL.format(d=d)).content, idx, d)
    except (AdapterError, NotAvailable, ValueError) as e:
        log.info("index close file unavailable: %s", e)
    hist: dict[str, list[dict]] = {}
    for r in db.rows(conn, "SELECT * FROM index_snapshot WHERE index_name=? AND trade_date<? AND trade_date>=? "
                           "ORDER BY trade_date DESC", (idx, d.isoformat(), (d - timedelta(days=400)).isoformat())):
        hist.setdefault(r["symbol"], []).append(r)
    rows = build_from_bhavcopy(eod.to_dict("records"), members, idx, d, hist, index_row)
    log.info("%s rebuilt from bhavcopy for %s: %d of %d members", idx, d, len(rows) - bool(index_row), len(members))
    return rows


def load_index_closes(settings=None, conn=None, days: int | None = None) -> int:
    """All NSE indices (sectors + broad market) with P/E, P/B, dividend yield. Backfills 45 days the first time."""
    s, conn, reg = _ctx(settings, conn)
    have = conn.execute("SELECT COUNT(DISTINCT trade_date) FROM index_daily").fetchone()[0]
    days = days or (45 if have < 15 else 6)
    n, d, br = 0, date.today() - timedelta(days=days), Breaker("NSE index file")
    while d <= date.today() and not br.open:
        try:
            rows = reg.call("index_close", "index_close", d)
            cols = list(rows[0].keys())
            with db.tx(conn):
                conn.executemany(f"INSERT OR REPLACE INTO index_daily({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                 [tuple(r[c] for c in cols) for r in rows])
            n += len(rows)
            br.ok()
        except NotAvailable:
            pass
        except (AdapterError, IndexError) as e:
            log.warning("index file %s failed: %s", d, e)
            br.fail(e)
        d += timedelta(days=1)
    return n


def refresh_ipos(settings=None, conn=None) -> int:
    """IPOs open now / opening soon / listed in the last 3 weeks (merged by symbol; live status wins)."""
    s, conn, reg = _ctx(settings, conn)
    rows = reg.call("ipos", "ipos")
    now = datetime.now().isoformat(timespec="seconds")
    cols = ["symbol", "company", "board", "status", "open_date", "close_date", "price_low", "price_high", "issue_price",
            "shares_offered", "subscribed_times", "listing_date"]
    with db.tx(conn):
        for r in rows:
            vals = [r.get(c) for c in cols]
            conn.execute(f"INSERT INTO ipos({','.join(cols)}, updated_at) VALUES ({','.join('?' * len(cols))}, ?) "
                         f"ON CONFLICT(symbol) DO UPDATE SET " + ", ".join(f"{c}=COALESCE(excluded.{c}, {c})" for c in cols[1:])
                         + ", updated_at=excluded.updated_at", (*vals, now))
    return len(rows)


def refresh_macro(settings=None, conn=None) -> int:
    s, conn, reg = _ctx(settings, conn)
    try:
        pts = reg.call("macro", "latest")
    except (AdapterError, NotAvailable) as e:
        log.warning("macro failed: %s", e)
        return 0
    with db.tx(conn):
        for p in pts:
            conn.execute("INSERT OR REPLACE INTO macro VALUES (?,?,?,?,?,?)",
                         (p.indicator, p.as_of, p.value, p.unit, p.source, p.note))
    return len(pts)


def post_market(settings=None, conn=None) -> dict:
    """The 18:30 IST job: today's EOD + delivery, deals, FII/DII, insider trades, smart-money alerts."""
    s, conn, _ = _ctx(settings, conn)
    out = {"eod_rows": load_eod(s, conn, days=1)}
    out |= refresh_institutional(s, conn)
    out["smart_money_alerts"] = smart_money_alerts(s, conn)
    return out


# ----------------------------------------------------------------------------- alerts
def smart_money_alerts(settings=None, conn=None, min_pct: float = 50.0, spike: float = 1.5) -> list[str]:
    """Delivery % well above its 20-day average, and bulk/block/insider activity in watchlist names."""
    s, conn, _ = _ctx(settings, conn)
    msgs = []
    for sym in sorted(db.watch_symbols(conn)):
        d = db.delivery(conn, sym, 21)
        if len(d) >= 10:
            today, avg = d["deliv_pct"].iloc[-1], d["deliv_pct"].iloc[:-1].mean()
            if today >= min_pct and avg and today >= spike * avg:
                msgs.append(f"{sym}: delivery {today:.0f}% vs 20-day avg {avg:.0f}%")
    since = (date.today() - timedelta(days=1)).isoformat()
    for r in db.rows(conn, "SELECT * FROM deals WHERE deal_date>=?", (since,)):
        if r["symbol"] in db.watch_symbols(conn):
            msgs.append(f"{r['symbol']}: {r['kind']} deal {r['side']} {r['qty']:,.0f} @ ₹{r['price'] or 0:,.2f} by {r['client_name']}")
    if msgs:
        alerts.send(s, "🏦 Smart-money watch\n" + "\n".join(msgs))
    return msgs


def daily_alerts(settings=None, conn=None) -> list[str]:
    s, conn, _ = _ctx(settings, conn)
    wl = {w["symbol"]: w["alert_days"] for w in db.watchlist(conn)}
    if not wl:
        return []
    msgs = []
    for e in db.upcoming_events(conn, days=max(wl.values()), symbols=set(wl)):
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


# backwards-compatible name used by the API / UI
def load_prices(settings=None, conn=None, days: int = 5) -> int:
    return load_eod(settings, conn, days=days)


JOBS = {
    "eod": lambda a: load_eod(days=a or 5),
    "adjusted": lambda a: load_adjusted(years=a or 5),
    "actions": lambda a: refresh_corporate_actions(),
    "filings": lambda a: refresh_filings(),
    "xbrl": lambda a: refresh_xbrl(),
    "institutional": lambda a: refresh_institutional(),
    "postmarket": lambda a: post_market(),
    "macro": lambda a: refresh_macro(),
    "market": lambda a: refresh_index_snapshot(),
    "sectors": lambda a: load_index_closes(days=a),
    "ipos": lambda a: refresh_ipos(),
    "alerts": lambda a: daily_alerts(),
    "sources": lambda a: registry().describe(),
}

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    arg = int(sys.argv[2]) if len(sys.argv) > 2 else None
    if cmd in JOBS:
        res = JOBS[cmd](arg)
        print(pd.DataFrame(res).to_string() if isinstance(res, list) and res and isinstance(res[0], dict) else res)
    else:
        print(__doc__)
