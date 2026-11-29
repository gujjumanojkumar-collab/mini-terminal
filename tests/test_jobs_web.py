"""Jobs through a fake registry (no network), the read-only hosted API, snapshot export, Kite Personal tier."""
import importlib
import sqlite3
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from data_adapters import AdapterError, NotAvailable
from terminal import db, jobs

ROOT = Path(__file__).resolve().parent.parent


class FakeReg:
    def __init__(self, handlers):
        self.handlers, self.chains = handlers, {"announcements": []}

    def call(self, cap, method, *a, **k):
        h = self.handlers.get((cap, method))
        if h is None:
            raise AdapterError("no handler")
        return h(*a, **k)

    def describe(self):
        return []


@pytest.fixture
def fake(monkeypatch):
    def install(handlers):
        monkeypatch.setattr(jobs, "registry", lambda s=None: FakeReg(handlers))
    return install


def test_load_eod_stores_delivery_and_skips_holidays(settings, conn, fake):
    db.add_to_watchlist(conn, "DEMOX")

    def eod(d):
        if d.weekday() >= 5:
            raise NotAvailable("weekend")
        return pd.DataFrame([{"symbol": s, "date": d, "open": 10, "high": 11, "low": 9, "close": 10.5, "volume": 1000,
                              "deliv_qty": 600, "deliv_pct": 60.0, "source": "fake"} for s in ("DEMOX", "OTHER")])

    fake({("eod_prices", "eod"): eod})
    n = jobs.load_eod(settings, conn, days=6)
    assert n >= 4  # only watchlist symbol stored, weekends skipped
    d = db.delivery(conn, "DEMOX")
    assert d["deliv_pct"].iloc[-1] == 60.0
    assert db.rows(conn, "SELECT COUNT(*) n FROM price_bars WHERE symbol='OTHER'")[0]["n"] == 0


def test_adjusted_falls_back_to_local_bonus_adjustment(settings, conn, fake):
    db.add_to_watchlist(conn, "DEMOX")
    days = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=4)
    raw = pd.DataFrame({"symbol": "DEMOX", "date": days.date, "open": [200, 202, 101, 102], "high": [204, 204, 103, 104],
                        "low": [198, 200, 100, 101], "close": [202, 204, 102, 103], "volume": 100})
    db.upsert_bars(conn, raw)
    db.insert(conn, "dividend_calendar", dict(symbol="DEMOX", exchange="NSE", event_type="BONUS", purpose="Bonus 1:1",
                                              ex_date=days[2].date().isoformat()))
    fake({("adjusted_prices", "adjusted_daily"): lambda *a, **k: (_ for _ in ()).throw(AdapterError("yahoo 429"))})
    assert jobs.load_adjusted(settings, conn)["DEMOX"] == 4
    adj = db.get_bars(conn, "DEMOX")  # adjusted preferred
    assert list(adj["close"]) == [101, 102, 102, 103]
    assert list(db.get_bars(conn, "DEMOX", adjusted=False)["close"]) == [202, 204, 102, 103]


def test_institutional_job_dedupes(settings, conn, fake):
    deals = pd.DataFrame([{"deal_date": date(2026, 11, 27), "kind": "BULK", "symbol": "DEMOX", "security_name": "Demo",
                           "client_name": "FUND", "side": "BUY", "qty": 1000.0, "price": 10.0, "remarks": "", "source": "t"}])
    fake({
        ("bulk_block_deals", "deals_today"): lambda: deals.copy(),
        ("fii_dii", "fii_dii"): lambda: [{"trade_date": date(2026, 11, 27), "category": "FII", "buy_cr": 1.0, "sell_cr": 2.0,
                                         "net_cr": -1.0, "source": "t"}],
        ("insider_trades", "insider_trades"): lambda a, b: [],
    })
    assert jobs.refresh_institutional(settings, conn)["deals"] == 1
    assert jobs.refresh_institutional(settings, conn)["deals"] == 0  # same rows again: no duplicates
    assert db.rows(conn, "SELECT net_cr FROM fii_dii")[0]["net_cr"] == -1.0


def test_xbrl_growth_from_previous_year(conn):
    db.insert(conn, "filings", dict(symbol="DEMOX", source="NSE", category="RESULTS", filed_at="2025-11-05",
                                     pdf_url="x1", period_end="2025-09-30", consolidated=1, revenue_cr=1000.0, pat_cr=110.0))
    row = jobs._with_growth(conn, dict(symbol="DEMOX", period_end="2026-09-30", consolidated=True, revenue_cr=1200.0, pat_cr=165.0))
    assert row["revenue_yoy_pct"] == 20.0 and row["pat_yoy_pct"] == 50.0


def test_hosted_api_is_read_only(settings, monkeypatch):
    monkeypatch.setenv("PUBLIC_READONLY", "1")
    import scripts.demo_data as demo
    import terminal.api as api

    demo.main(days=300, db_path=settings.db_path)
    api = importlib.reload(api)
    c = TestClient(api.app)
    assert c.get("/health").json()["dataset"] == "demo"
    assert c.post("/orders/enter", json={"symbol": "DEMOA", "entry": 100, "stop": 95}).status_code == 403
    assert c.post("/killswitch").status_code == 403
    assert c.post("/jobs/eod").status_code == 403
    assert c.post("/backtest", json={}).status_code == 200  # read-only compute is allowed
    assert c.get("/fii-dii").json() and c.get("/deals").json() and c.get("/insider").json() and c.get("/macro").json()
    assert c.get("/delivery/DEMOA").json()[0]["deliv_pct"] is not None
    chains = {x["capability"]: x["active"] for x in c.get("/sources").json()["chains"]}
    assert "kite_historical" not in chains["adjusted_prices"]


def test_export_snapshot_strips_private_tables(settings, tmp_path):
    import scripts.demo_data as demo

    demo.main(days=60, db_path=settings.db_path)
    conn = db.connect(settings.db_path)
    db.insert(conn, "trade_log", dict(mode="PAPER", strategy_id="t", symbol="DEMOA", exchange="NSE", side="BUY", qty=1,
                                      order_type="LIMIT", product="CNC", status="FILLED"))
    out = tmp_path / "snap.db"
    subprocess.run([sys.executable, str(ROOT / "scripts" / "export_snapshot.py"), "--out", str(out)], check=True,
                   env={**__import__("os").environ, "TERMINAL_DB": settings.db_path}, capture_output=True)
    s = sqlite3.connect(out)
    assert s.execute("SELECT COUNT(*) FROM trade_log").fetchone()[0] == 0
    assert s.execute("SELECT value FROM meta WHERE key='dataset'").fetchone()[0] == "snapshot"
    assert s.execute("SELECT COUNT(*) FROM price_bars").fetchone()[0] > 0


def test_kite_personal_tier_uses_free_prices(settings):
    from terminal.execution.brokers import KiteBroker
    from terminal.execution.risk import RiskError

    b = KiteBroker.__new__(KiteBroker)  # skip login
    b.s, b.ltp_fallback = settings, (lambda s: 104.2 if s == "DEMOX" else None)
    assert settings.kite_tier == "personal"
    assert b.ltp("DEMOX") == 104.2
    with pytest.raises(RiskError, match="No free price"):
        b.ltp("NOPE")


def test_hosted_requirements_cover_api_imports():
    """Vercel installs only requirements.txt. FastAPI's File/Form routes need python-multipart at import time:
    without it the whole serverless function crashes (FUNCTION_INVOCATION_FAILED)."""
    reqs = (ROOT / "requirements.txt").read_text().lower()
    for pkg in ("fastapi", "pydantic", "pandas", "numpy", "requests", "python-multipart"):
        assert pkg in reqs, f"{pkg} missing from requirements.txt (needed by the hosted API)"


def test_parallel_requests_do_not_break_the_shared_connection(settings):
    """The dashboard fires ~12 requests at once (ticker, hero, sparklines); none may fail."""
    import asyncio

    import httpx2 as httpx

    import scripts.demo_data as demo
    import terminal.api as api

    demo.main(days=120, db_path=settings.db_path)
    api = importlib.reload(api)

    async def run():
        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            paths = ["/watchlist", "/market", "/alerts", "/health"] + [f"/prices/DEMO{x}?days=30" for x in "ABCDE"] * 4
            return await asyncio.gather(*[c.get(p) for p in paths])

    for _ in range(3):  # several event loops, like a serverless runtime may use
        rs = asyncio.run(run())
        assert all(r.status_code == 200 for r in rs), [r.status_code for r in rs]
