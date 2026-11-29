"""Corporate-action explainer: bonus / split / dividend wording, eligibility date, voice intent, calendar endpoint."""
import importlib
from datetime import date, timedelta

import pandas as pd
from fastapi.testclient import TestClient

from agents.explain import explain, previous_trading_day
from agents.orchestrator import Jarvis
from terminal import db


def _weekday_after(n):
    d = date.today() + timedelta(days=n)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _event(conn, sym, et, purpose, ex, **kw):
    return db.insert(conn, "dividend_calendar", dict(symbol=sym, exchange="NSE", event_type=et, purpose=purpose,
                                                     ex_date=ex.isoformat(), record_date=ex.isoformat(), **kw))


def _price(conn, sym, px, days_back=1):
    d = date.today() - timedelta(days=days_back)
    db.upsert_bars(conn, pd.DataFrame([{"symbol": sym, "date": d, "open": px, "high": px, "low": px, "close": px, "volume": 1}]))


def test_bonus_explained_with_example_and_buy_by_date(conn):
    ex = _weekday_after(3)
    _price(conn, "TECHMX", 1813.90)
    eid = _event(conn, "TECHMX", "BONUS", "Bonus 1:1", ex, face_value=5.0)
    r = explain(conn, event_id=eid)
    assert "1 for 1 bonus" in r.speech and "half" in r.speech and "close of" in r.speech
    rows = dict((k, v) for k, v in r.tables[0].rows if k)
    assert rows["Last day to buy and still qualify"].startswith(previous_trading_day(conn, ex)[0].strftime("%A"))
    assert "200 × ~₹906.95" in str(r.tables[0].rows)
    assert any("nseindia.com" in c.url and "TECHMX" in c.url for c in r.citations)


def test_buy_by_skips_weekend():
    import sqlite3

    from terminal.db import SCHEMA

    c = sqlite3.connect(":memory:")
    c.executescript(SCHEMA)
    monday = date(2026, 11, 30)
    assert previous_trading_day(c, monday) == (date(2026, 11, 27), False)  # Friday, holiday-unaware without data


def test_split_and_dividend(conn):
    _price(conn, "SPLITCO", 1000.0)
    sid = _event(conn, "SPLITCO", "SPLIT", "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share", _weekday_after(5))
    assert "5 shares of ₹2" in explain(conn, event_id=sid).speech
    _price(conn, "DIVCO", 500.0)
    did = _event(conn, "DIVCO", "DIVIDEND", "Interim Dividend - Rs 10 Per Share", _weekday_after(5), amount_per_share=10.0,
                 dividend_type="INTERIM")
    sp = explain(conn, event_id=did).speech
    assert "₹10.00 per share" in sp and "2.00 percent" in sp


def test_jarvis_voice_explain_and_unknown(settings, conn):
    _event(conn, "TECHM", "BONUS", "Bonus 1:1", _weekday_after(2))
    j = Jarvis(settings, conn)
    r = j.handle("What does the Tech Mahindra bonus mean?", "e1", "voice")
    assert r.agent == "explain" and r.intent.symbol == "TECHM" and "bonus" in r.speech
    assert j.handle("explain the bonus", "e1").intent.symbol == "TECHM"  # only one upcoming bonus -> that one
    none = j.handle("explain the RANDOMCO split", "e1")
    assert not none.ok and none.citations


def test_explain_endpoint(settings, conn):
    eid = _event(conn, "TECHM", "BONUS", "Bonus 1:1", _weekday_after(2))
    import terminal.api as api

    api = importlib.reload(api)
    r = TestClient(api.app).get(f"/agent/explain/{eid}").json()
    assert r["agent"] == "explain" and r["title"].startswith("TECHM")
