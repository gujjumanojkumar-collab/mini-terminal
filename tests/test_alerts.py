"""Retail opportunity alerts: deadlines, what-you-get wording, filters, Jarvis, API."""
import importlib
from datetime import date, timedelta

from fastapi.testclient import TestClient

from terminal import alert_rules, db


def _wd(n):
    d = date.today() + timedelta(days=n)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _ev(conn, sym, et, purpose, ex, **kw):
    return db.insert(conn, "dividend_calendar", dict(symbol=sym, exchange="NSE", event_type=et, purpose=purpose,
                                                     ex_date=ex.isoformat(), record_date=ex.isoformat(), **kw))


def _close(conn, sym, px):
    with db.tx(conn):
        conn.execute("INSERT OR REPLACE INTO latest_close VALUES (?,?,?)", (sym, date.today().isoformat(), px))


def test_deadline_order_and_rupee_figures(conn):
    _close(conn, "DIVCO", 250.0)
    _close(conn, "BONCO", 1000.0)
    _ev(conn, "DIVCO", "DIVIDEND", "Final Dividend - Rs 10 Per Share", _wd(9), amount_per_share=10.0, dividend_type="FINAL")
    _ev(conn, "BONCO", "BONUS", "Bonus 1:2", _wd(3))
    _ev(conn, "OLDCO", "SPLIT", "Face Value Split From Rs 10 To Rs 1", date.today() - timedelta(days=3))
    _ev(conn, "MEETCO", "BOARD_MEETING", "Results", _wd(2))
    a = alert_rules.build(conn)
    assert [x["symbol"] for x in a] == ["BONCO", "DIVCO"]  # soonest deadline first; passed + board meetings excluded
    assert "100 shares become 150" in a[0]["what_you_get"]
    d = a[1]
    assert d["yield_pct"] == 4.0 and "₹4,000 on ₹1 lakh" in d["what_you_get"] and "High yield (4.0%)" in d["tags"]
    assert d["buy_by"] < d["ex_date"]
    passed = alert_rules.build(conn, include_passed=True)
    assert passed[-1]["symbol"] == "OLDCO" and passed[-1]["group"] == "Deadline passed"


def test_filters(conn):
    db.add_to_watchlist(conn, "MINE")
    _close(conn, "LOWY", 1000.0)
    _ev(conn, "LOWY", "DIVIDEND", "Dividend - Rs 1 Per Share", _wd(5), amount_per_share=1.0)
    _ev(conn, "MINE", "BONUS", "Bonus 1:1", _wd(6))
    assert [x["symbol"] for x in alert_rules.build(conn, watch_only=True)] == ["MINE"]
    assert "LOWY" not in [x["symbol"] for x in alert_rules.build(conn, min_yield=1.0)]
    assert alert_rules.build(conn, nifty500_only=True) == []  # no NIFTY 500 snapshot in this DB


def test_jarvis_and_api(settings, conn):
    _ev(conn, "TECHM", "BONUS", "Bonus 1:1", _wd(2))
    from agents.orchestrator import Jarvis

    r = Jarvis(settings, conn).handle("any opportunities?", "a1")
    assert r.agent == "briefing" and "TECHM bonus issue" in r.speech
    import terminal.api as api

    api = importlib.reload(api)
    body = TestClient(api.app).get("/alerts").json()
    assert body["summary"]["total"] == 1 and body["items"][0]["type"] == "BONUS"
