"""Fill the database with MADE-UP data so the dashboard works offline.

Symbols are fake (DEMOA ... DEMOE) on purpose, so demo numbers are never mistaken
for real market data. Delete data/terminal.db to start clean.

    python scripts/demo_data.py
"""
from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from terminal import db  # noqa: E402
from terminal.config import get_settings  # noqa: E402

SYMBOLS = {"DEMOA": 450, "DEMOB": 1650, "DEMOC": 230, "DEMOD": 3100, "DEMOE": 780}


def make_prices(sym: str, start_price: float, days: int, rng: np.random.Generator) -> pd.DataFrame:
    idx = pd.bdate_range(end=pd.Timestamp.today().normalize() - pd.Timedelta(days=1), periods=days)
    regime = np.repeat(rng.normal(0.0004, 0.0012, size=days // 60 + 1), 60)[:days]
    rets = rng.normal(regime, 0.016)
    close = start_price * np.exp(np.cumsum(rets))
    open_ = close * (1 + rng.normal(0, 0.004, days))
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.008, days)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.008, days)))
    vol = rng.lognormal(13, 0.4, days) * (1 + 3 * (rets > 0.03))
    return pd.DataFrame(
        {"symbol": sym, "date": idx.date, "open": open_.round(2), "high": high.round(2),
         "low": low.round(2), "close": close.round(2), "volume": vol.round()}
    )


def main(days: int = 750) -> None:
    s = get_settings()
    conn = db.connect(s.db_path)
    rng = np.random.default_rng(7)
    for sym, p0 in SYMBOLS.items():
        db.add_to_watchlist(conn, sym, "NSE", sector="Demo", alert_days=7, notes="made-up demo data")
        bars = make_prices(sym, p0, days, rng)
        db.upsert_bars(conn, bars)

        # quarterly results filings (made up)
        rev = rng.uniform(800, 6000)
        for q_end in pd.date_range(end=pd.Timestamp.today(), periods=days // 63, freq="QE"):
            growth = rng.normal(0.14, 0.12)
            pat_g = growth + rng.normal(0.05, 0.15)
            rev *= 1 + growth / 4
            opm = rng.uniform(12, 28)
            flags = [{"flag": "Exceptional items in P&L", "snippet": "(demo)"}] if rng.random() < 0.12 else []
            filed = (q_end + pd.Timedelta(days=int(rng.integers(25, 45)))).replace(hour=16, minute=30)
            if filed > pd.Timestamp.today():
                continue
            db.insert(conn, "filings", dict(
                symbol=sym, source="MANUAL", category="RESULTS",
                subject=f"Financial results for quarter ended {q_end:%d-%b-%Y} (DEMO)",
                filed_at=filed.isoformat(), pdf_url=f"demo://{sym}/{q_end:%Y%m%d}", period_end=str(q_end.date()),
                consolidated=1, unit="crore", revenue_cr=round(rev, 2), ebitda_cr=round(rev * opm / 100, 2),
                opm_pct=round(opm, 2), pat_cr=round(rev * opm / 100 * 0.55, 2),
                revenue_yoy_pct=round(100 * growth, 2), pat_yoy_pct=round(100 * pat_g, 2), red_flags=flags,
                summary=f"DEMO · Rev ₹{rev:,.0f} cr ({100*growth:+.1f}% YoY) · OPM {opm:.1f}%",
                parse_method="demo", parse_confidence=1.0,
            ), or_ignore=True)

        # upcoming events (made up)
        ex = date.today() + timedelta(days=int(rng.integers(2, 25)))
        amt = round(float(rng.uniform(1, 20)), 2)
        last = float(bars.close.iloc[-1])
        db.insert(conn, "dividend_calendar", dict(
            symbol=sym, exchange="NSE", event_type="DIVIDEND", purpose=f"Interim Dividend - Rs {amt} Per Share (DEMO)",
            dividend_type="INTERIM", amount_per_share=amt, ex_date=ex.isoformat(), record_date=ex.isoformat(),
            yield_at_ex_pct=round(100 * amt / last, 3),
        ), or_ignore=True)
        bm = date.today() + timedelta(days=int(rng.integers(1, 30)))
        db.insert(conn, "dividend_calendar", dict(
            symbol=sym, exchange="NSE", event_type="BOARD_MEETING",
            purpose="Financial Results / Dividend (DEMO)", meeting_date=bm.isoformat(),
        ), or_ignore=True)
    print(f"Demo data written to {s.db_path}: {len(SYMBOLS)} symbols × {days} days")


if __name__ == "__main__":
    main()
