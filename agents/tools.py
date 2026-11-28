"""Read-only data tools the agents call. Plain typed functions over the local database:
they never touch the network and never place orders, so any agent (or LLM) can call them safely."""
from __future__ import annotations

import json
from datetime import date, timedelta

import pandas as pd

from terminal import db


def latest_trading_day(conn) -> str | None:
    r = conn.execute("SELECT MAX(date) FROM price_bars WHERE deliv_pct IS NOT NULL").fetchone()
    return r[0] if r else None


def delivery_spikes(conn, symbols: set[str] | None = None, min_pct: float = 40.0, top: int = 5) -> list[dict]:
    """Latest delivery % vs its own 20-day average, biggest jumps first."""
    out = []
    for sym in sorted(symbols if symbols is not None else db.watch_symbols(conn)):
        d = db.delivery(conn, sym, 21)
        if len(d) < 6:
            continue
        today, avg = float(d["deliv_pct"].iloc[-1]), float(d["deliv_pct"].iloc[:-1].mean())
        if today >= min_pct and avg > 0:
            out.append({"symbol": sym, "date": str(d["date"].iloc[-1])[:10], "deliv_pct": round(today, 1),
                        "avg20": round(avg, 1), "ratio": round(today / avg, 2), "close": float(d["close"].iloc[-1])})
    return sorted(out, key=lambda r: r["ratio"], reverse=True)[:top]


def delivery_for(conn, symbol: str) -> dict | None:
    d = db.delivery(conn, symbol, 21)
    if d.empty:
        return None
    avg = float(d["deliv_pct"].iloc[:-1].mean()) if len(d) > 1 else None
    return {"symbol": symbol, "date": str(d["date"].iloc[-1])[:10], "deliv_pct": round(float(d["deliv_pct"].iloc[-1]), 1),
            "avg20": round(avg, 1) if avg else None, "close": float(d["close"].iloc[-1])}


def price_for(conn, symbol: str) -> dict | None:
    bars = db.get_bars(conn, symbol, adjusted=False).tail(2)
    if bars.empty:
        return None
    c = bars["close"]
    return {"symbol": symbol, "date": str(bars.index[-1].date()), "close": float(c.iloc[-1]),
            "chg_pct": round(100 * (c.iloc[-1] / c.iloc[-2] - 1), 2) if len(c) > 1 else None}


def atr(conn, symbol: str, n: int = 14) -> float | None:
    from terminal.strategy.indicators import atr as _atr

    bars = db.get_bars(conn, symbol).tail(n * 4)
    if len(bars) < n + 1:
        return None
    v = _atr(bars, n).iloc[-1]
    return None if pd.isna(v) else float(v)


def upcoming_dividends(conn, days: int = 10, symbols: set[str] | None = None) -> list[dict]:
    return [e for e in db.upcoming_events(conn, days, symbols if symbols is not None else db.watch_symbols(conn))
            if e["event_type"] == "DIVIDEND"]


def upcoming_meetings(conn, days: int = 30, symbols: set[str] | None = None) -> list[dict]:
    return [e for e in db.upcoming_events(conn, days, symbols if symbols is not None else db.watch_symbols(conn))
            if e["event_type"] == "BOARD_MEETING"]


def recent_filings(conn, since_days: int = 1, symbols: set[str] | None = None, limit: int = 10) -> list[dict]:
    since = (date.today() - timedelta(days=since_days)).isoformat()
    w = symbols if symbols is not None else db.watch_symbols(conn)
    out = [f for f in db.filings(conn, limit=500) if f["filed_at"][:10] >= since and f["symbol"] in w]
    for f in out:
        f["bullets"] = json.loads(f["bullets"]) if f.get("bullets") else []
    return out[:limit]


def latest_filing(conn, symbol: str, categories=("BOARD_OUTCOME", "RESULTS")) -> dict | None:
    for f in db.filings(conn, symbol, limit=20):
        if f["category"] in categories:
            f["bullets"] = json.loads(f["bullets"]) if f.get("bullets") else []
            return f
    return None


def deals(conn, since_days: int = 1, symbols: set[str] | None = None) -> list[dict]:
    since = (date.today() - timedelta(days=since_days)).isoformat()
    rows = db.rows(conn, "SELECT * FROM deals WHERE deal_date >= ? ORDER BY deal_date DESC, qty DESC", (since,))
    w = symbols if symbols is not None else db.watch_symbols(conn)
    return [r for r in rows if r["symbol"] in w]


def insider(conn, since_days: int = 3, symbols: set[str] | None = None) -> list[dict]:
    since = (date.today() - timedelta(days=since_days)).isoformat()
    rows = db.rows(conn, "SELECT symbol, person, category, txn_type, qty, disclosed_at, regulation FROM insider_trades "
                         "WHERE COALESCE(txn_to, disclosed_at) >= ? ORDER BY disclosed_at DESC", (since,))
    w = symbols if symbols is not None else db.watch_symbols(conn)
    return [r for r in rows if r["symbol"] in w]


def fmt_inr(v: float | None, d: int = 0) -> str:
    if v is None:
        return "n/a"
    s = f"{abs(v):,.{d}f}"
    # Indian grouping for the integer part: 12,34,567
    whole, _, frac = s.replace(",", "").partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        head = ",".join([head[max(i - 2, 0):i] for i in range(len(head), 0, -2)][::-1])
        whole = f"{head},{tail}"
    return ("-" if v < 0 else "") + "₹" + whole + (f".{frac}" if frac else "")
